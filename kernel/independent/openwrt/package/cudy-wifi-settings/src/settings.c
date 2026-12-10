// SPDX-License-Identifier: GPL-2.0-only
/* rpcd executable: validate the profile and optionally queue a live AP reload. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#include <json-c/json.h>
#include <mbedtls/md.h>
#include <mbedtls/pkcs5.h>
#include <mbedtls/platform_util.h>
#include <mbedtls/sha256.h>
#include <uci.h>

#define CONFIG "/etc/config/cudy_wifi_boot"
#define INITIAL_SETUP "/etc/cudy-wifi-initial-setup"
#define READY "/tmp/cudy-wifi-boot/ready"
#define APPLY_RESULT "/tmp/cudy-wifi-apply.result"
#define PROFILE_LOCK "/tmp/cudy-wifi-settings.lock"
#define APPLY_HELPER "/usr/libexec/cudy-wifi-apply"
#define CHANNEL_TABLE "/usr/share/cudy-wifi/cudy-ap-channels"
#define CHANNEL_MASKS 6
enum { HIDDEN, ISOLATE, MAX_CLIENTS, TX_POWER };
enum { AP_AUTO, AP_LEGACY, AP_HT, AP_VHT, AP_HE };
static const char *const ap_modes[] = { "auto", "legacy", "11n", "11ac", "11ax" };
enum { SECURITY_OPEN, SECURITY_WPA, SECURITY_WPA2, SECURITY_WPA3, SECURITY_WPA2WPA3 };
static const char *const security_modes[] = { "open", "wpa", "wpa2", "wpa3", "wpa2wpa3" };

static bool uses_sae(int security)
{
	return security == SECURITY_WPA3 || security == SECURITY_WPA2WPA3;
}

static const struct {
	const char *name;
	const char *hostapd;
	int fallback, min, max;
} band_options[] = {
	[HIDDEN] = { "hidden", "ignore_broadcast_ssid=", 0, 0, 1 },
	[ISOLATE] = { "isolate", "ap_isolate=", 0, 0, 1 },
	[MAX_CLIENTS] = { "max_clients", "max_num_sta=", 0, 0, 256 },
	[TX_POWER] = { "tx_power", NULL, 10, 1, 20 },
};

#define BAND_OPTION_COUNT (sizeof(band_options) / sizeof(band_options[0]))

struct band {
	unsigned char ssid[33];
	size_t len;
	char key[127];
	char country[3];
	int channel, width, ap_mode, security;
	int options[BAND_OPTION_COUNT];
};

struct profile {
	struct band band[2];
	char revision[65], country[3];
	int shutdown_5g_first;
	bool shared_credentials;
};

static void option_key(char key[32], const char *name, int band)
{
	snprintf(key, 32, "%s_%s", name, band ? "5g" : "2g");
}

static bool parse_number(const char *s, int min, int max, int *out)
{
	if (!s || !*s || (*s == '0' && s[1]) || strspn(s, "0123456789") != strlen(s)) return false;
	long n = strtol(s, NULL, 10);
	if (n < min || n > max) return false;
	*out = (int)n;
	return true;
}

static bool parse_ap_mode(const char *s, int *out)
{
	if (!s) return false;
	for (size_t i = 0; i < sizeof(ap_modes) / sizeof(ap_modes[0]); i++) {
		if (!strcmp(s, ap_modes[i])) { *out = (int)i; return true; }
	}
	return false;
}

static bool parse_security(const char *s, int *out)
{
	if (!s) return false;
	for (size_t i = 0; i < sizeof(security_modes) / sizeof(security_modes[0]); i++) {
		if (!strcmp(s, security_modes[i])) { *out = (int)i; return true; }
	}
	return false;
}

static bool radio_profile_ok(int band, const struct band *b)
{
	if (!band && b->ap_mode == AP_VHT) return false;
	if (b->width == 20) return true;
	if (b->width == 40) return b->ap_mode != AP_LEGACY;
	return band && b->ap_mode == AP_AUTO &&
		(b->width == 80 || b->width == 160);
}

static bool country_code_ok(const char *s)
{
	return s && strlen(s) == 2 && s[0] >= 'A' && s[0] <= 'Z' && s[1] >= 'A' && s[1] <= 'Z';
}

/* Country table columns are 2.4 GHz at 20/40 and 5 GHz at 20/40/80/160 MHz. */
static bool read_channels(const char *country, unsigned int masks[CHANNEL_MASKS], json_object *catalog)
{
	FILE *table = fopen(CHANNEL_TABLE, "r");
	if (!table) return false;
	char name[3], line[96];
	bool found = false;
	while (fgets(line, sizeof(line), table)) {
		unsigned int values[CHANNEL_MASKS];
		if (sscanf(line, "%2[A-Z] %u %u %u %u %u %u", name,
			&values[0], &values[1], &values[2], &values[3], &values[4], &values[5]) != 7 || !country_code_ok(name))
			continue;
		if (catalog) {
			json_object *entry = json_object_new_array();
			for (size_t i = 0; i < CHANNEL_MASKS; i++) json_object_array_add(entry, json_object_new_int64(values[i]));
			json_object_object_add(catalog, name, entry);
		}
		if (country && !strcmp(name, country)) {
			memcpy(masks, values, sizeof(values));
			found = true;
			break;
		}
	}
	fclose(table);
	return found;
}

static int channel_bit(int band, int channel)
{
	if (!band)
		return channel >= 1 && channel <= 13 ? channel - 1 : -1;
	if (channel >= 36 && channel <= 64 && channel % 4 == 0)
		return (channel - 36) / 4;
	if (channel >= 100 && channel <= 144 && channel % 4 == 0)
		return 8 + (channel - 100) / 4;
	if (channel >= 149 && channel <= 177 && channel % 4 == 1)
		return 20 + (channel - 149) / 4;
	return -1;
}

static bool country_channel_ok(const unsigned int masks[CHANNEL_MASKS], int band, const struct band *b)
{
	int slot = (band ? 2 : 0) + (b->width == 40);
	if (b->width == 80) slot = 4;
	if (b->width == 160) slot = 5;
	int bit = channel_bit(band, b->channel);
	return bit >= 0 && (masks[slot] & (1u << bit)) != 0;
}

static json_object *error(const char *message)
{
	json_object *o = json_object_new_object();
	json_object_object_add(o, "ok", json_object_new_boolean(false));
	json_object_object_add(o, "error", json_object_new_string(message));
	return o;
}

static void hex(const unsigned char *p, size_t len, char *out)
{
	static const char digits[] = "0123456789abcdef";
	for (size_t i = 0; i < len; i++) {
		out[2*i] = digits[p[i] >> 4]; out[2*i+1] = digits[p[i] & 15];
	}
	out[2*len] = 0;
}

static int unhex(const char *s, unsigned char *out, size_t cap)
{
	size_t len = strlen(s);
	if (!len || len % 2 || len / 2 > cap) return -1;
	for (size_t i = 0; i < len; i += 2) {
		int v[2];
		for (int j = 0; j < 2; j++) {
			char c = s[i+j];
			v[j] = c >= '0' && c <= '9' ? c-'0' : c >= 'a' && c <= 'f' ? c-'a'+10 : -1;
			if (v[j] < 0) return -1;
		}
		out[i/2] = (v[0] << 4) | v[1];
	}
	return (int)(len / 2);
}

static bool valid_ssid(const unsigned char *s, size_t len)
{
	if (!len || len > 32) return false;
	for (size_t i = 0; i < len;) {
		unsigned int c = s[i++], min;
		int n;
		if (c < 0x80) { if (c < 32 || c == 127) return false; continue; }
		if ((c & 0xe0) == 0xc0) { c &= 0x1f; n = 1; min = 0x80; }
		else if ((c & 0xf0) == 0xe0) { c &= 0x0f; n = 2; min = 0x800; }
		else if ((c & 0xf8) == 0xf0) { c &= 7; n = 3; min = 0x10000; }
		else return false;
		while (n--) { if (i == len || (s[i] & 0xc0) != 0x80) return false; c = (c << 6) | (s[i++] & 0x3f); }
		if (c < min || c > 0x10ffff || (c >= 0xd800 && c <= 0xdfff)) return false;
	}
	return true;
}

static bool channel_ok(int band, int c)
{
	return channel_bit(band, c) >= 0;
}

static bool valid_password(const unsigned char *password, size_t len)
{
	if (len < 8 || len > 63) return false;
	for (size_t i = 0; i < len; i++) {
		if (password[i] < 32 || password[i] > 126) return false;
	}
	return true;
}

static bool valid_sae_key(const char *key)
{
	unsigned char password[63];
	int len = key ? unhex(key, password, sizeof(password)) : -1;
	bool valid = len >= 0 && valid_password(password, (size_t)len);
	mbedtls_platform_zeroize(password, sizeof(password));
	return valid;
}

static bool same_credentials(const struct band *a, const struct band *b)
{
	return a->security == b->security && a->len == b->len && !memcmp(a->ssid, b->ssid, a->len) &&
		!strcmp(a->key, b->key);
}

static bool load_profile(struct profile *p)
{
	char data[4097]; unsigned char digest[32], decoded[32];
	struct stat st;
	if (lstat(CONFIG, &st) || !S_ISREG(st.st_mode) || st.st_size <= 0 || st.st_size > 4096) return false;
	FILE *f = fopen(CONFIG, "r");
	if (!f) return false;
	size_t n = fread(data, 1, sizeof(data)-1, f);
	bool good = !ferror(f) && n == (size_t)st.st_size;
	fclose(f); data[n] = 0;
	if (!good || memchr(data, 0, n) || mbedtls_sha256((unsigned char *)data, n, digest, 0)) return false;
	hex(digest, 32, p->revision);
	struct uci_context *ctx = uci_alloc_context();
	struct uci_package *pkg = NULL;
	f = fmemopen(data, n, "r");
	if (!ctx || !f) { if (ctx) uci_free_context(ctx); if (f) fclose(f); return false; }
	good = uci_import(ctx, f, "cudy_wifi_boot", &pkg, true) == UCI_OK;
	fclose(f);
	struct uci_section *main = NULL; struct uci_element *e;
	unsigned int masks[CHANNEL_MASKS];
	if (good) uci_foreach_element(&pkg->sections, e) {
		if (!strcmp(e->name, "main") && !strcmp(uci_to_section(e)->type, "boot")) main = uci_to_section(e);
	}
	good = main != NULL;
	bool unconfigured = false;
	if (good) {
		const char *enabled = uci_lookup_option_string(ctx, main, "enabled");
		const char *country = uci_lookup_option_string(ctx, main, "country");
		const char *shutdown = uci_lookup_option_string(ctx, main, "shutdown_5g_first");
		const char *shared = uci_lookup_option_string(ctx, main, "shared_credentials");
		p->shared_credentials = shared && !strcmp(shared, "1");
		p->shutdown_5g_first = 1;
		unconfigured = enabled && !strcmp(enabled, "0") && !access(INITIAL_SETUP, F_OK);
		good = enabled && (!strcmp(enabled, "1") || unconfigured) &&
			country_code_ok(country) && read_channels(country, masks, NULL) &&
			(!shutdown || parse_number(shutdown, 0, 1, &p->shutdown_5g_first));
		if (good) memcpy(p->country, country, sizeof(p->country));
	}
	for (int i = 0; good && i < 2; i++) {
		const char *ssid = uci_lookup_option_string(ctx, main, i ? "ssid2_5g" : "ssid2_2g");
		const char *key;
		const char *channel = uci_lookup_option_string(ctx, main, i ? "channel_5g" : "channel_2g");
		const char *security = uci_lookup_option_string(ctx, main, i ? "security_5g" : "security_2g");
		int length = ssid ? unhex(ssid, p->band[i].ssid, 32) : -1;
		char *end = NULL;
		long c = channel ? strtol(channel, &end, 10) : i ? 36 : 1;
		p->band[i].security = SECURITY_WPA2;
		good = (!security || parse_security(security, &p->band[i].security));
		bool sae = uses_sae(p->band[i].security);
		key = uci_lookup_option_string(ctx, main, sae ?
			(i ? "sae_password_hex_5g" : "sae_password_hex_2g") : (i ? "psk_5g" : "psk_2g"));
		bool credentials_ok = unconfigured ? !ssid && !key && p->band[i].security == SECURITY_WPA2 :
			length > 0 && valid_ssid(p->band[i].ssid, (size_t)length) &&
			(p->band[i].security == SECURITY_OPEN || (sae ? valid_sae_key(key) :
			 (key && unhex(key, decoded, sizeof(decoded)) == 32)));
		good = good && credentials_ok &&
			(!channel || (channel[0] && end && !*end)) && c <= 196 && c >= 1 && channel_ok(i, (int)c);
		if (good) {
			p->band[i].len = unconfigured ? 0 : (size_t)length;
			p->band[i].ssid[p->band[i].len] = 0;
			mbedtls_platform_zeroize(p->band[i].key, sizeof(p->band[i].key));
			if (!unconfigured && p->band[i].security != SECURITY_OPEN)
				memcpy(p->band[i].key, key, strlen(key) + 1);
			p->band[i].channel = (int)c;
		}
		char name[32];
		option_key(name, "width", i);
		const char *width = uci_lookup_option_string(ctx, main, name);
		option_key(name, "ap_mode", i);
		const char *mode = uci_lookup_option_string(ctx, main, name);
		struct band *band = &p->band[i];
		const char *wide = i ? uci_lookup_option_string(ctx, main, "wide_width_5g") : NULL;
		bool use_default = !width || (i == 1 && !strcmp(width, "80"));
		band->width = 20;
		band->ap_mode = AP_AUTO;
		good = good && (!mode || parse_ap_mode(mode, &band->ap_mode));
		if (good && use_default && i == 1 && band->ap_mode != AP_LEGACY) {
			band->width = 40;
			if (!country_channel_ok(masks, i, band))
				band->width = 20;
		}
		if (wide)
			good = good && parse_number(wide, 80, 160, &band->width) && (band->width == 80 || band->width == 160);
		else
			good = good && (use_default || parse_number(width, 20, 40, &band->width));
		good = good && radio_profile_ok(i, band) && country_channel_ok(masks, i, band);
		for (size_t j = 0; good && j < BAND_OPTION_COUNT; j++) {
			option_key(name, band_options[j].name, i);
			const char *value = uci_lookup_option_string(ctx, main, name);
			p->band[i].options[j] = band_options[j].fallback;
			good = !value || parse_number(value, band_options[j].min, band_options[j].max,
				&p->band[i].options[j]);
		}
	}
	if (good && p->shared_credentials && !same_credentials(&p->band[0], &p->band[1]))
		p->shared_credentials = false;
	uci_free_context(ctx); mbedtls_platform_zeroize(data, sizeof(data)); mbedtls_platform_zeroize(decoded, sizeof(decoded));
	return good;
}

static bool file_is(const char *path, const char *value)
{
	char buf[128]; FILE *f = fopen(path, "r");
	if (!f) return false;
	bool ok = fgets(buf, sizeof(buf), f) != NULL; fclose(f);
	if (ok) buf[strcspn(buf, "\r\n")] = 0;
	return ok && !strcmp(buf, value);
}

static bool persistent(void)
{
	if (!file_is("/sys/class/ubi/ubi0_16/name", "owrt_data") ||
	    !file_is("/sys/class/ubi/ubi0/mtd_num", "3") ||
	    !file_is("/sys/class/ubi/ubi0/ro_mode", "0") ||
	    !file_is("/sys/class/mtd/mtd3/name", "image")) return false;
	FILE *f = fopen("/proc/self/mounts", "r");
	if (!f) return false;
	char source[128], target[128], type[32], opts[1024], line[1536]; bool own = false, upper = false;
	while (fgets(line, sizeof(line), f)) {
		if (sscanf(line, "%127s %127s %31s %1023s", source, target, type, opts) != 4) continue;
		if (!strcmp(target, "/overlay") && !strcmp(type, "ubifs") && !strncmp(opts, "rw,", 3) &&
		    (!strcmp(source, "/dev/ubi0_16") || !strcmp(source, "ubi0:owrt_data") || !strcmp(source, "ubi:owrt_data"))) own = true;
		if (!strcmp(target, "/") && !strcmp(type, "overlay") && strstr(opts, "upperdir=/overlay/upper,")) upper = true;
	}
	fclose(f); return own && upper;
}

static bool active_band(int i, struct band *b)
{
	char path[64], line[256]; bool ssid = false, key = false, channel = false;
	bool security_ok = true, sae_key = false, sae_require_mfp = false;
	int sae_mode = SECURITY_OPEN, pmf = 0;
	b->width = 20;
	b->ap_mode = AP_AUTO;
	b->security = SECURITY_OPEN;
	for (size_t j = 0; j < BAND_OPTION_COUNT; j++) b->options[j] = band_options[j].fallback;
	snprintf(path, sizeof(path), "/tmp/cudy-ap-%s.conf", i ? "5g" : "2g");
	FILE *f = fopen(path, "r"); if (!f) return false;
	while (fgets(line, sizeof(line), f)) {
		line[strcspn(line, "\r\n")] = 0;
		if (!strncmp(line, "ssid2=", 6)) { int n = unhex(line+6, b->ssid, 32); ssid = n > 0 && valid_ssid(b->ssid, (size_t)n); if (ssid) { b->len = n; b->ssid[n] = 0; } }
		else if (!strncmp(line, "wpa_psk=", 8) && strlen(line+8) == 64) { memcpy(b->key, line+8, 65); key = true; }
		else if (!strcmp(line, "wpa_key_mgmt=SAE")) sae_mode = SECURITY_WPA3;
		else if (!strcmp(line, "wpa_key_mgmt=WPA-PSK SAE")) sae_mode = SECURITY_WPA2WPA3;
		else if (!strncmp(line, "ieee80211w=", 11)) parse_number(line + 11, 0, 2, &pmf);
		else if (!strcmp(line, "sae_require_mfp=1")) sae_require_mfp = true;
		else if (!strncmp(line, "wpa_passphrase=", 15) &&
			 valid_password((const unsigned char *)line + 15, strlen(line + 15))) {
			hex((const unsigned char *)line + 15, strlen(line + 15), b->key);
			sae_key = true;
		}
		else if (!strncmp(line, "wpa=", 4)) security_ok = parse_number(line + 4, SECURITY_OPEN, SECURITY_WPA2, &b->security);
		else if (!strncmp(line, "channel=", 8)) { b->channel = atoi(line+8); channel = channel_ok(i, b->channel); }
		else if (!strncmp(line, "country_code=", 13) && country_code_ok(line + 13))
			memcpy(b->country, line + 13, sizeof(b->country));
		else if (!strcmp(line, "vht_oper_chwidth=1") || !strcmp(line, "he_oper_chwidth=1")) b->width = 80;
		else if (b->width == 20 && !strncmp(line, "ht_capab=[HT40", 14)) b->width = 40;
		else if (!strncmp(line, "# cudy_ap_mode=", 15)) parse_ap_mode(line + 15, &b->ap_mode);
		for (size_t j = 0; j < BAND_OPTION_COUNT; j++) {
			const char *prefix = band_options[j].hostapd;
			if (prefix && !strncmp(line, prefix, strlen(prefix)))
				parse_number(line + strlen(prefix), band_options[j].min, band_options[j].max,
					&b->options[j]);
		}
	}
	fclose(f);
	mbedtls_platform_zeroize(line, sizeof(line));
	if (uses_sae(sae_mode)) {
		bool mfp_ok = sae_mode == SECURITY_WPA3 ? pmf == 2 : pmf == 1 && sae_require_mfp;
		security_ok = security_ok && b->security == SECURITY_WPA2 && mfp_ok && sae_key && !key;
		b->security = sae_mode;
		key = sae_key;
	} else if (sae_key) {
		security_ok = false;
	}
	snprintf(path, sizeof(path), "/tmp/cudy-wifi-boot/channel_%s", i ? "5g" : "2g");
	f = fopen(path, "r");
	if (f) {
		int actual;
		if (fgets(line, sizeof(line), f)) {
			line[strcspn(line, "\r\n")] = 0;
			if (parse_number(line, 1, 196, &actual) && channel_ok(i, actual)) {
				b->channel = actual;
				channel = true;
			}
		}
		fclose(f);
	}
	snprintf(path, sizeof(path), "/tmp/cudy-wifi-boot/width_%s", i ? "5g" : "2g");
	f = fopen(path, "r");
	if (f) {
		if (fgets(line, sizeof(line), f)) {
			line[strcspn(line, "\r\n")] = 0;
			int width;
			if (parse_number(line, 20, 160, &width) &&
			    (width == 20 || width == 40 || (i && (width == 80 || width == 160))))
				b->width = width;
		}
		fclose(f);
	}
	snprintf(path, sizeof(path), "/tmp/cudy-wifi-boot/power_%s", i ? "5g" : "2g");
	f = fopen(path, "r");
	if (f) {
		if (fgets(line, sizeof(line), f)) {
			line[strcspn(line, "\r\n")] = 0;
			parse_number(line, band_options[TX_POWER].min, band_options[TX_POWER].max,
				&b->options[TX_POWER]);
		}
		fclose(f);
	}
	if (b->security == SECURITY_OPEN) mbedtls_platform_zeroize(b->key, sizeof(b->key));
	return ssid && security_ok && (b->security == SECURITY_OPEN || key) && channel && b->country[0];
}

static bool same_ap(const struct band *a, const struct band *b)
{
	return same_credentials(a, b) && a->options[HIDDEN] == b->options[HIDDEN] &&
		a->options[ISOLATE] == b->options[ISOLATE] && a->options[MAX_CLIENTS] == b->options[MAX_CLIENTS];
}

static bool same_radio_profile(const struct band *a, const struct band *b)
{
	return a->channel == b->channel && a->width == b->width && a->ap_mode == b->ap_mode;
}

static void add_apply_result(json_object *o, const char *revision)
{
	char rev[65], state[24];
	FILE *f = fopen(APPLY_RESULT, "r");
	if (!f) return;
	bool known = fscanf(f, "%64s %23s", rev, state) == 2 && !strcmp(rev, revision);
	fclose(f);
	if (!known) return;
	if (!strcmp(state, "applying")) {
		int lock = open(PROFILE_LOCK, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
		if (lock >= 0) {
			if (!flock(lock, LOCK_SH | LOCK_NB)) strcpy(state, "failed");
			close(lock);
		}
	}
	json_object_object_add(o, "apply_state", json_object_new_string(state));
}

static bool can_start(void)
{
	return !access(INITIAL_SETUP, F_OK) && !access(APPLY_HELPER, X_OK) &&
		access("/tmp/cudy-wifi-boot", F_OK) && errno == ENOENT;
}

static json_object *status(const struct profile *p)
{
	json_object *o = json_object_new_object(); struct band active[2] = {0};
	bool running = !access(READY, F_OK), pending = false, fallback = false;
	json_object_object_add(o, "ok", json_object_new_boolean(true));
	json_object_object_add(o, "persistent", json_object_new_boolean(persistent()));
	json_object_object_add(o, "can_start", json_object_new_boolean(can_start()));
	json_object_object_add(o, "revision", json_object_new_string(p->revision));
	json_object_object_add(o, "country", json_object_new_string(p->country));
	json_object_object_add(o, "shared_credentials", json_object_new_boolean(p->shared_credentials));
	json_object *catalog = json_object_new_object();
	read_channels(NULL, NULL, catalog);
	json_object_object_add(o, "country_channels", catalog);
	for (int i = 0; i < 2; i++) {
		bool known = active_band(i, &active[i]); char key[32];
		snprintf(key, sizeof(key), "ssid_%s", i ? "5g" : "2g");
		json_object_object_add(o, key, json_object_new_string_len((char *)p->band[i].ssid, (int)p->band[i].len));
		snprintf(key, sizeof(key), "channel_%s", i ? "5g" : "2g");
		json_object_object_add(o, key, json_object_new_int(p->band[i].channel));
		option_key(key, "width", i);
		json_object_object_add(o, key, json_object_new_int(p->band[i].width));
		option_key(key, "ap_mode", i);
		json_object_object_add(o, key, json_object_new_string(ap_modes[p->band[i].ap_mode]));
		option_key(key, "security", i);
		json_object_object_add(o, key, json_object_new_string(security_modes[p->band[i].security]));
		for (size_t j = 0; j < BAND_OPTION_COUNT; j++) {
			option_key(key, band_options[j].name, i);
			json_object_object_add(o, key, json_object_new_int(p->band[i].options[j]));
		}
		if (!known || strcmp(active[i].country, p->country) || !same_ap(&active[i], &p->band[i]) ||
		    !same_radio_profile(&active[i], &p->band[i]) ||
		    active[i].options[TX_POWER] != p->band[i].options[TX_POWER]) pending = true;
		running = running && known;
		if (known) {
			char path[64], requested[32];
			snprintf(path, sizeof(path), "/tmp/cudy-wifi-boot/fallback_%s", i ? "5g" : "2g");
			snprintf(requested, sizeof(requested), "%d %d %s", p->band[i].channel,
				p->band[i].width, ap_modes[p->band[i].ap_mode]);
			fallback = fallback || (!strcmp(active[i].country, p->country) && file_is(path, requested));
			snprintf(key, sizeof(key), "active_ssid_%s", i ? "5g" : "2g");
			json_object_object_add(o, key, json_object_new_string_len((char *)active[i].ssid, (int)active[i].len));
			snprintf(key, sizeof(key), "active_channel_%s", i ? "5g" : "2g");
			json_object_object_add(o, key, json_object_new_int(active[i].channel));
			snprintf(key, sizeof(key), "active_width_%s", i ? "5g" : "2g");
			json_object_object_add(o, key, json_object_new_int(active[i].width));
		}
	}
	json_object_object_add(o, "running", json_object_new_boolean(running));
	json_object_object_add(o, "pending", json_object_new_boolean(pending));
	json_object_object_add(o, "fallback", json_object_new_boolean(running && fallback));
	add_apply_result(o, p->revision);
	mbedtls_platform_zeroize(active, sizeof(active)); return o;
}

static const char *string_value(json_object *o, const char *key, size_t *length)
{
	json_object *v;
	if (!json_object_object_get_ex(o, key, &v) || json_object_get_type(v) != json_type_string) return NULL;
	const char *s = json_object_get_string(v); *length = json_object_get_string_len(v);
	return strlen(s) == *length ? s : NULL;
}

static bool integer_value(json_object *v, int min, int max, int *out)
{
	if (!json_object_is_type(v, json_type_int)) return false;
	int64_t value = json_object_get_int64(v);
	if (value < min || value > max) return false;
	*out = (int)value;
	return true;
}

static const char *save_credentials(json_object *request, int index, struct band *band)
{
	size_t len;
	const char *ssid = string_value(request, index ? "ssid_5g" : "ssid_2g", &len);
	if (!ssid || !valid_ssid((const unsigned char *)ssid, len))
		return "SSID must be 1-32 UTF-8 bytes without control characters.";
	bool changed = len != band->len || memcmp(ssid, band->ssid, len);
	memcpy(band->ssid, ssid, len + 1);
	band->len = len;
	const char *name = index ? "security_5g" : "security_2g";
	bool was_sae = uses_sae(band->security);
	json_object *value;
	if (json_object_object_get_ex(request, name, &value) &&
	    !parse_security(string_value(request, name, &len), &band->security))
		return "Choose a supported Wi-Fi security mode.";
	if (band->security == SECURITY_OPEN) {
		mbedtls_platform_zeroize(band->key, sizeof(band->key));
		return NULL;
	}
	const char *password = string_value(request, index ? "password_5g" : "password_2g", &len);
	if (!password) return "Password fields must be strings.";
	bool sae = uses_sae(band->security);
	if (!len)
		return was_sae != sae || (!sae && changed) || !band->key[0] ?
			"Enter a password for the selected security mode and network name." : NULL;
	if (!valid_password((const unsigned char *)password, len))
		return "Password must be 8-63 printable ASCII characters.";
	mbedtls_platform_zeroize(band->key, sizeof(band->key));
	if (sae) {
		hex((const unsigned char *)password, len, band->key);
		return NULL;
	}
	unsigned char key[32];
	bool derived = !mbedtls_pkcs5_pbkdf2_hmac_ext(MBEDTLS_MD_SHA1, (const unsigned char *)password, len,
		band->ssid, band->len, 4096, sizeof(key), key);
	if (derived) hex(key, sizeof(key), band->key);
	mbedtls_platform_zeroize(key, sizeof(key));
	return derived ? NULL : "Password derivation failed.";
}

static bool advanced_key(const char *name)
{
	if (!strcmp(name, "width_2g") || !strcmp(name, "width_5g") ||
	    !strcmp(name, "ap_mode_2g") || !strcmp(name, "ap_mode_5g") ||
	    !strcmp(name, "security_2g") || !strcmp(name, "security_5g")) return true;
	for (int i = 0; i < 2; i++) {
		for (size_t j = 0; j < BAND_OPTION_COUNT; j++) {
			char key[32];
			option_key(key, band_options[j].name, i);
			if (!strcmp(name, key)) return true;
		}
	}
	return false;
}

static bool atomic_save(const struct profile *p)
{
	char temp[] = "/etc/config/.cudy_wifi_boot.XXXXXX", ssid[2][65];
	for (int i = 0; i < 2; i++) hex(p->band[i].ssid, p->band[i].len, ssid[i]);
	int fd = mkstemp(temp); if (fd < 0) return false;
	FILE *f = fdopen(fd, "w");
	if (!f) { close(fd); unlink(temp); return false; }
	bool ok = !fchmod(fd, 0600) && !fchown(fd, 0, 0);
	if (ok) ok = fprintf(f, "config boot 'main'\n\toption enabled '1'\n\toption country '%s'\n"
		"\toption shutdown_5g_first '%d'\n", p->country, p->shutdown_5g_first) > 0;
	if (ok && p->shared_credentials)
		ok = fputs("\toption shared_credentials '1'\n", f) >= 0;
	for (int i = 0; ok && i < 2; i++) {
		const char *band = i ? "5g" : "2g";
		const struct band *b = &p->band[i];
		/* Older firmware can still boot this profile at 20 MHz. */
		bool wide = i && b->width > 40;
		ok = fprintf(f, "\toption ssid2_%s '%s'\n\toption security_%s '%s'\n\toption channel_%s '%d'\n"
			"\toption width_%s '%d'\n\toption ap_mode_%s '%s'\n",
			band, ssid[i], band, security_modes[b->security], band, b->channel,
			band, wide ? 20 : b->width, band, ap_modes[b->ap_mode]) > 0;
		if (ok && wide)
			ok = fprintf(f, "\toption wide_width_5g '%d'\n", b->width) > 0;
		if (ok && b->security != SECURITY_OPEN)
			ok = fprintf(f, "\toption %s_%s '%s'\n",
				uses_sae(b->security) ? "sae_password_hex" : "psk", band, b->key) > 0;
		for (size_t j = 0; ok && j < BAND_OPTION_COUNT; j++) {
			char name[32];
			option_key(name, band_options[j].name, i);
			ok = fprintf(f, "\toption %s '%d'\n", name, p->band[i].options[j]) > 0;
		}
	}
	if (fflush(f) || fsync(fd)) ok = false;
	if (fclose(f)) ok = false;
	if (ok && rename(temp, CONFIG)) ok = false;
	if (!ok) unlink(temp);
	if (ok) { fd = open("/etc/config", O_RDONLY | O_DIRECTORY); if (fd >= 0) { fsync(fd); close(fd); } }
	return ok;
}

static bool live_width_pair(int from, int to)
{
	return (from == 80 && (to == 40 || to == 160)) || ((from == 40 || from == 160) && to == 80);
}

static const char *live_plan(const struct profile *p, unsigned int *reload, unsigned int *power, int *from_width)
{
	if (access(READY, F_OK) || access(APPLY_HELPER, X_OK))
		return "Live apply is unavailable until both Wi-Fi networks have started.";
	for (int i = 0; i < 2; i++) {
		struct band active = {0};
		bool known = active_band(i, &active);
		const struct band *desired = &p->band[i];
		bool same_country = !strcmp(active.country, p->country);
		bool same_radio = same_country && same_radio_profile(&active, desired);
		bool same_security = active.security == desired->security;
		bool switch_width = i && same_country && active.channel == 36 && desired->channel == 36 &&
			active.ap_mode == AP_AUTO && desired->ap_mode == AP_AUTO && live_width_pair(active.width, desired->width);
		if (switch_width) *from_width = active.width;
		if (!same_ap(&active, desired)) *reload |= 1u << i;
		if (active.options[TX_POWER] != desired->options[TX_POWER]) *power |= 1u << i;
		mbedtls_platform_zeroize(&active, sizeof(active));
		if (!known) return "Live apply requires both Wi-Fi networks to be running.";
		if (!same_radio && !switch_width) return "This radio change requires a reboot. Use Save to queue it.";
		if (!same_security) return "Security mode changes require a reboot. Use Save to queue them.";
	}
	if (*from_width && (p->band[0].width != 20 || p->band[0].ap_mode != AP_AUTO))
		return "Live width changes require the 2.4 GHz AP at 20 MHz in Driver default mode. Use Save for the next reboot.";
	if (*from_width && (*reload || *power))
		return "Apply the channel width separately from other Wi-Fi settings.";
	return NULL;
}

static bool start_apply(int lock, const char *revision, unsigned int reload, unsigned int power,
		       int from_width, int to_width, bool start)
{
	char reload_arg[8], power_arg[8], from_arg[16], to_arg[16];
	snprintf(reload_arg, sizeof(reload_arg), "%u", reload & 3u);
	snprintf(power_arg, sizeof(power_arg), "%u", power & 3u);
	snprintf(from_arg, sizeof(from_arg), "%d", from_width);
	snprintf(to_arg, sizeof(to_arg), "%d", to_width);
	int ready[2];
	if (pipe2(ready, O_CLOEXEC)) return false;
	pid_t child = fork();
	if (child == 0) {
		close(ready[0]);
		/* The shell holds the profile lock on fd 3 and closes it for daemons. */
		if (ready[1] == 3) {
			int report = fcntl(ready[1], F_DUPFD_CLOEXEC, 4);
			if (report < 0) { (void)write(ready[1], "!", 1); _exit(1); }
			close(ready[1]); ready[1] = report;
		}
		bool inherited_lock = lock == 3 ? !fcntl(lock, F_SETFD, 0) : dup2(lock, 3) == 3;
		int null = open("/dev/null", O_RDWR);
		if (inherited_lock && null >= 0 && setsid() >= 0 &&
		    dup2(null, STDIN_FILENO) >= 0 && dup2(null, STDOUT_FILENO) >= 0 &&
		    dup2(null, STDERR_FILENO) >= 0) {
			if (null > STDERR_FILENO) close(null);
			execl(APPLY_HELPER, APPLY_HELPER, revision, reload_arg, power_arg, from_arg, to_arg,
			      start ? "start" : "apply", (char *)NULL);
		}
		(void)write(ready[1], "!", 1);
		_exit(1);
	}
	close(ready[1]);
	char failed;
	ssize_t bytes;
	do { bytes = read(ready[0], &failed, 1); } while (bytes < 0 && errno == EINTR);
	close(ready[0]);
	return child > 0 && bytes == 0;
}

static bool write_apply_result(const char *revision, const char *state)
{
	char temp[] = APPLY_RESULT ".XXXXXX";
	int fd = mkstemp(temp);
	if (fd < 0) return false;
	bool ok = dprintf(fd, "%s %s\n", revision, state) > 0;
	if (close(fd)) ok = false;
	if (ok && rename(temp, APPLY_RESULT)) ok = false;
	if (!ok) unlink(temp);
	return ok;
}

static json_object *save(json_object *request, bool apply)
{
	if (geteuid() || !persistent()) return error("Private persistent settings storage is unavailable. Save is disabled.");
	int lock = open(PROFILE_LOCK, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0600);
	struct stat st;
	if (lock < 0 || fstat(lock, &st) || !S_ISREG(st.st_mode) || st.st_uid || flock(lock, LOCK_EX | LOCK_NB)) {
		if (lock >= 0) close(lock);
		return error("Another save is in progress. Reload and try again.");
	}
	struct profile p = {0}; json_object *result = NULL; size_t n;
	if (!load_profile(&p)) { result = error("The saved Wi-Fi profile is invalid. Review it over SSH."); goto done; }
	const char *revision = string_value(request, "revision", &n);
	if (!revision || n != 64 || strcmp(revision, p.revision)) { result = error("Settings changed in another session. Reload this page."); goto done; }
	json_object_object_foreach(request, name, value) {
		(void)value;
		if (strcmp(name,"revision") && strcmp(name,"ssid_2g") && strcmp(name,"ssid_5g") &&
		    strcmp(name,"channel_2g") && strcmp(name,"channel_5g") && strcmp(name,"password_2g") &&
		    strcmp(name,"password_5g") && strcmp(name,"ubus_rpc_session") && strcmp(name,"country") &&
		    strcmp(name,"shared_credentials") && !advanced_key(name)) {
			result = error("Unsupported settings field."); goto done;
		}
	}
	json_object *country_value;
	if (json_object_object_get_ex(request, "country", &country_value)) {
		const char *country = string_value(request, "country", &n);
		if (!country_code_ok(country)) { result = error("Choose a valid country code."); goto done; }
		memcpy(p.country, country, sizeof(p.country));
	}
	json_object *shared_value;
	bool has_shared = json_object_object_get_ex(request, "shared_credentials", &shared_value);
	int shared = 0;
	if (has_shared && !integer_value(shared_value, 0, 1, &shared)) {
		result = error("Invalid shared network setting."); goto done;
	}
	unsigned int masks[CHANNEL_MASKS];
	if (!read_channels(p.country, masks, NULL)) {
		result = error("This country has no supported channel plan for both APs."); goto done;
	}
	for (int i = 0; i < 2; i++) {
		json_object *v;
		if (!json_object_object_get_ex(request, i ? "channel_5g" : "channel_2g", &v) ||
		    !integer_value(v, 1, 196, &p.band[i].channel) || !channel_ok(i, p.band[i].channel)) {
			result = error("Choose a supported channel for each band."); goto done;
		}
		char name[32];
		option_key(name, "width", i);
		if (json_object_object_get_ex(request, name, &v) && !integer_value(v, 20, i ? 160 : 40, &p.band[i].width)) {
			result = error("Invalid channel width."); goto done;
		}
		option_key(name, "ap_mode", i);
		if (json_object_object_get_ex(request, name, &v) && !parse_ap_mode(string_value(request, name, &n), &p.band[i].ap_mode)) {
			result = error("Invalid AP mode."); goto done;
		}
		if (!radio_profile_ok(i, &p.band[i])) {
			result = error("This band, channel width and AP mode cannot be used together."); goto done;
		}
		if (!country_channel_ok(masks, i, &p.band[i])) {
			result = error("Choose a channel and width available in the selected country."); goto done;
		}
		for (size_t j = 0; j < BAND_OPTION_COUNT; j++) {
			option_key(name, band_options[j].name, i);
			if (json_object_object_get_ex(request, name, &v) &&
			    !integer_value(v, band_options[j].min, band_options[j].max, &p.band[i].options[j])) {
				result = error("Check the transmit power, client limit and AP options."); goto done;
			}
		}
		if (!shared || i == 1) {
			const char *reason = save_credentials(request, i, &p.band[i]);
			if (reason) { result = error(reason); goto done; }
		}
	}
	if (shared) {
		/* Both APs advertise the same SSID and use the same credential. */
		p.band[0].len = p.band[1].len;
		memcpy(p.band[0].ssid, p.band[1].ssid, p.band[1].len + 1);
		p.band[0].security = p.band[1].security;
		memcpy(p.band[0].key, p.band[1].key, sizeof(p.band[0].key));
	}
	if (has_shared)
		p.shared_credentials = shared;
	else if (p.shared_credentials && !same_credentials(&p.band[0], &p.band[1]))
		p.shared_credentials = false;
	unsigned int reload = 0, power = 0;
	int from_width = 0;
	bool start = apply && can_start();
	if (apply && !start) {
		const char *reason = live_plan(&p, &reload, &power, &from_width);
		if (reason) { result = error(reason); goto done; }
	}
	if (!atomic_save(&p) || !load_profile(&p)) { result = error("Could not save the Wi-Fi profile. Reload before trying again."); goto done; }
	(void)unlink(APPLY_RESULT);
	result = status(&p);
	if (start || reload || power || from_width) {
		bool queued = write_apply_result(p.revision, "applying") &&
			start_apply(lock, p.revision, reload, power, from_width, p.band[1].width, start);
		if (!queued) write_apply_result(p.revision, "failed");
		json_object_object_add(result, "apply_state", json_object_new_string(queued ? "applying" : "failed"));
	}
done:
	mbedtls_platform_zeroize(&p, sizeof(p)); close(lock); return result;
}

static int selftest(void)
{
	unsigned char key[32]; char encoded[65];
	if (mbedtls_pkcs5_pbkdf2_hmac_ext(MBEDTLS_MD_SHA1, (const unsigned char *)"password", 8,
	    (const unsigned char *)"IEEE", 4, 4096, sizeof(key), key)) return 1;
	hex(key, sizeof(key), encoded); mbedtls_platform_zeroize(key, sizeof(key));
	if (strcmp(encoded, "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e")) return 1;
	if (!valid_sae_key("70617373776f7264") || valid_sae_key("70617373776f720a") ||
	    valid_sae_key("70617373776f726") || valid_sae_key("70617373776f72")) return 1;
	if (!valid_ssid((const unsigned char *)"SSID", 4) || valid_ssid((const unsigned char *)"a\n", 2) ||
	    valid_ssid((const unsigned char *)"\xc0\xaf", 2) || channel_ok(0,14) || channel_ok(1,52)) return 1;
	puts("CUDY_WIFI_SETTINGS_SELFTEST_PASS PBKDF2 UTF8 channels"); return 0;
}

int main(int argc, char **argv)
{
	if (argc == 2 && !strcmp(argv[1], "selftest")) return selftest();
	if (argc == 2 && !strcmp(argv[1], "list")) {
		const char *fields = "{\"revision\":\"\",\"ssid_2g\":\"\",\"ssid_5g\":\"\",\"country\":\"\","
		     "\"password_2g\":\"\",\"password_5g\":\"\",\"channel_2g\":32,\"channel_5g\":32,"
		     "\"hidden_2g\":32,\"hidden_5g\":32,\"isolate_2g\":32,\"isolate_5g\":32,"
		     "\"max_clients_2g\":32,\"max_clients_5g\":32,\"tx_power_2g\":32,\"tx_power_5g\":32,"
		     "\"width_2g\":32,\"width_5g\":32,\"ap_mode_2g\":\"\",\"ap_mode_5g\":\"\","
		     "\"security_2g\":\"\",\"security_5g\":\"\",\"shared_credentials\":32}";
		printf("{\"status\":{},\"save\":%s,\"apply\":%s}\n", fields, fields);
		return 0;
	}
	if (argc != 3 || strcmp(argv[1], "call")) return 1;
	char data[8193]; size_t n = fread(data, 1, sizeof(data), stdin);
	json_object *request = NULL, *result = NULL; struct json_tokener *tok = json_tokener_new();
	if (tok && n && n < sizeof(data)) {
		json_tokener_set_flags(tok, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
		request = json_tokener_parse_ex(tok, data, (int)n);
		if (json_tokener_get_error(tok) != json_tokener_success || !request || json_object_get_type(request) != json_type_object) {
			if (request) json_object_put(request);
			request = NULL;
		}
	}
	if (!request) result = error("Invalid settings request.");
	else if (!strcmp(argv[2], "status")) { struct profile p = {0}; result = load_profile(&p) ? status(&p) : error("The saved Wi-Fi profile is invalid."); mbedtls_platform_zeroize(&p, sizeof(p)); }
	else if (!strcmp(argv[2], "save")) result = save(request, false);
	else if (!strcmp(argv[2], "apply")) result = save(request, true);
	else result = error("Unknown method.");
	puts(json_object_to_json_string_ext(result, JSON_C_TO_STRING_PLAIN));
	json_object_put(result); if (request) json_object_put(request); if (tok) json_tokener_free(tok);
	mbedtls_platform_zeroize(data, sizeof(data)); return 0;
}
