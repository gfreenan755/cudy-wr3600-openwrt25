'use strict';
'require view';
'require rpc';
'require ui';
'require poll';
'require dom';

var radios = [ { band: '2g', dev: 'wl1' }, { band: '5g', dev: 'wl0' } ];
var callAssoc = rpc.declare({ object: 'iwinfo', method: 'assoclist', params: [ 'device' ], reject: true });
var callInfo = rpc.declare({ object: 'iwinfo', method: 'info', params: [ 'device' ], reject: true });
var saveFields = [ 'revision', 'country', 'ssid_2g', 'ssid_5g', 'password_2g', 'password_5g', 'channel_2g', 'channel_5g',
	'hidden_2g', 'hidden_5g', 'isolate_2g', 'isolate_5g', 'max_clients_2g', 'max_clients_5g',
	'tx_power_2g', 'tx_power_5g', 'width_2g', 'width_5g', 'ap_mode_2g', 'ap_mode_5g', 'security_2g', 'security_5g',
	'shared_credentials' ];

function hostapd(dev, method) {
	return L.resolveDefault(rpc.declare({ object: 'hostapd.' + dev, method: method, reject: true })(), {});
}

function rate(value) {
	return value > 0 ? _('%s Mbit/s').format((value / 1000).toFixed(1)) : '—';
}

function bandName(band) {
	return band === '2g' ? _('2.4 GHz') : _('5 GHz');
}

function tableHead(labels) {
	return E('thead', {}, [ E('tr', { 'class': 'tr table-titles' }, labels.map(function(label) {
		return E('th', { 'class': 'th', scope: 'col' }, [ label ]);
	})) ]);
}

function stationMessage(message) {
	return E('tr', { 'class': 'tr' }, [
		E('td', { 'class': 'td', colspan: 5 }, [ E('em', {}, [ message ]) ])
	]);
}

function row(label, field, description) {
	return E('div', { 'class': 'cbi-value' }, [ E('label', { 'class': 'cbi-value-title' }, [ label ]),
		E('div', { 'class': 'cbi-value-field' }, [ field, description ? E('div', { 'class': 'cbi-value-description' }, [ description ]) : '' ]) ]);
}

function channelMask(masks, band, width) {
	var slot = band === '2g' ? { 20: 0, 40: 1 } : { 20: 2, 40: 3, 80: 4, 160: 5 };
	return masks[slot[width]] || 0;
}

function allowedWidth(masks, band, width, mode) {
	return channelMask(masks, band, width) && (mode !== 'legacy' || width === '20') &&
		(Number(width) <= 40 || mode === 'auto');
}

return view.extend({
	callStatus: rpc.declare({ object: 'cudy-wifi-settings', method: 'status', expect: { '': {} } }),
	callSave: rpc.declare({
		object: 'cudy-wifi-settings', method: 'save',
		params: saveFields,
		expect: { '': {} }
	}),
	callApply: rpc.declare({ object: 'cudy-wifi-settings', method: 'apply', params: saveFields, expect: { '': {} } }),
	load: function() { return L.resolveDefault(this.callStatus(), {}); },
	refreshRadios: function() {
		return Promise.all(radios.map(function(radio) {
			return Promise.all([ hostapd(radio.dev, 'get_status'), hostapd(radio.dev, 'get_clients'),
				L.resolveDefault(callAssoc(radio.dev), {}), L.resolveDefault(callInfo(radio.dev), {}) ]).then(function(result) {
				var ap = result[0], clients = result[1].clients, stations = result[2].results;
				var info = result[3], reported = this.status['active_channel_' + radio.band];
				var channel = reported || info.channel || ap.channel;
				var frequency = reported ? (radio.band === '2g' ? 2407 : 5000) + 5 * reported : info.frequency || ap.freq;
				var width = this.status['active_width_' + radio.band];
				var active = ap.status === 'ENABLED' || ap.state === 'ENABLED' || frequency > 0;
				var name = ap.ssid || info.ssid;
				dom.content(this.live[radio.band], active ? [
					E('strong', {}, [ name || _('Access point') ]),
					E('div', {}, [ [
						channel ? _('Channel %s').format(channel) : '',
						frequency ? _('%s MHz').format(frequency) : '',
						width ? _('%s MHz wide').format(width) : info.htmode && info.htmode !== 'unknown' ? info.htmode : '',
						typeof(info.txpower) === 'number' ? _('%s dBm').format(info.txpower) : ''
					].filter(Boolean).join(' · ') ])
				] : E('em', {}, [ ap.status || ap.state ? _('Access point is inactive.') :
					_('Live radio status is unavailable.') ]));

				var byMac = {};
				if (Array.isArray(stations))
					stations.forEach(function(station) { byMac[station.mac.toLowerCase()] = station; });
				var connected = clients ? Object.keys(clients).filter(function(mac) {
					return clients[mac].assoc;
				}) : Object.keys(byMac);
				var columns = this.stationColumns;
				return {
					available: clients != null || Array.isArray(stations),
					rows: connected.sort().map(function(mac) {
						var s = byMac[mac.toLowerCase()] || {};
						var client = clients ? clients[mac] : {};
						var signal = s.signal < 0 ? s.signal : client.signal;
						var fallback = client.rate || {};
						var tx = (s.tx || {}).rate || fallback.tx;
						var rx = (s.rx || {}).rate || fallback.rx;
						return E('tr', { 'class': 'tr' }, [ bandName(radio.band), mac.toUpperCase(), signal < 0 ?
							_('%s dBm').format(signal) : '—', rate(tx), rate(rx) ].map(function(value, index) {
							return E('td', { 'class': 'td', 'data-title': columns[index] }, [ value ]);
						}));
					})
				};
			}.bind(this));
		}, this)).then(function(results) {
			var rows = results[0].rows.concat(results[1].rows);
			dom.content(this.stations, rows.length ? rows : stationMessage(results.some(function(result) {
				return result.available;
			}) ? _('No associated stations.') : _('Live station status is unavailable.')));
		}.bind(this));
	},
	message: function(status) {
		if (status.apply_state === 'applying' && status.width_5g === 160 && status.active_width_5g !== 160)
			return _('Applying Wi-Fi settings. 5 GHz may take about a minute to return while it checks the channel.');
		if (status.apply_state === 'applying')
			return _('Applying Wi-Fi settings. Reconnect if your Wi-Fi connection drops.');
		if (status.apply_state === 'restore_failed')
			return _('Live apply failed and the previous Wi-Fi state could not be restored completely. Use wired LAN to check the router.');
		if (status.apply_state === 'failed')
			return _('Live apply failed. Your settings are saved for the next boot.');
		if (status.fallback)
			return _('The driver did not accept the saved AP settings. Wi-Fi is running with fallback settings. Change the settings, then save and reboot.');
		if (!status.persistent)
			return _('Private persistent settings storage is unavailable. Saving is disabled.');
		if (status.can_start && !status.running)
			return _('Use Save & Apply to start Wi-Fi now.');
		if (!status.running)
			return _('Wi-Fi startup has not completed. Saved settings apply at the next full reboot.');
		if (status.pending)
			return _('Saved changes are waiting for the next full reboot.');
		return _('The saved settings match the running Wi-Fi networks.');
	},
	updateStatus: function(status) {
		this.status = status;
		var state = status.apply_state;
		this.banner.textContent = this.message(status);
		this.banner.className = 'alert-message ' + (status.fallback && state !== 'applying' || state === 'failed' || state === 'restore_failed' ? 'error' :
			status.pending || state === 'applying' ? 'warning' : 'success');
		this.updateButtons();
	},
	updateButtons: function() {
		var disabled = this.submitting || !this.status.persistent || this.status.apply_state === 'applying';
		this.button.disabled = disabled;
		this.applyButton.disabled = disabled || !(this.status.running || this.status.can_start);
	},
	refreshApply: function() {
		if (this.status.apply_state !== 'applying') return;
		return L.resolveDefault(this.callStatus(), {}).then(function(result) {
			if (result.ok) this.updateStatus(result);
		}.bind(this));
	},
	refreshChannels: function(initial) {
		var self = this;
		var masks = this.status.country_channels[this.fields.country.value] || [];
		radios.forEach(function(radio) {
			var band = radio.band;
			var width = self.fields['width_' + band];
			var channel = self.fields['channel_' + band];
			var mode = self.fields['ap_mode_' + band].value;
			var previous = initial ? String(self.status['channel_' + band]) : channel.value;
			var mask = allowedWidth(masks, band, width.value, mode) ? channelMask(masks, band, width.value) : 0;
			Array.from(width.options).forEach(function(option) {
				option.disabled = !allowedWidth(masks, band, option.value, mode);
			});
			var options = [ E('option', { value: '', disabled: '' }, [ _('Choose a channel') ]) ];
			var channels = band === '2g' ? Array.from({ length: 13 }, function(_, i) { return i + 1; }) :
				[ 36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144, 149, 153, 157, 161, 165, 169, 173, 177 ];
			channels.forEach(function(c, index) {
				if (!(mask & (1 << index))) return;
				var freq = (band === '2g' ? 2407 : 5000) + 5 * c;
				options.push(E('option', { value: String(c) }, [ _('%s (%s MHz)').format(c, freq) ]));
			});
			dom.content(channel, options);
			channel.value = options.some(function(option) { return option.value === previous; }) ? previous : '';
		});
	},
	refreshCredentialFields: function() {
		this.credentials2g.hidden = this.fields.shared_credentials.checked;
		this.sharedNote2g.hidden = !this.fields.shared_credentials.checked;
		for (var band of [ '2g', '5g' ]) {
			var open = this.fields['security_' + band].value === 'open';
			this.fields['password_' + band].disabled = open;
			this.passwordRows[band].hidden = open;
		}
	},
	editRadio: function(band, field) {
		var editor = this.editors[band];
		var trigger = document.activeElement;
		ui.showModal(_('Edit %s network').format(bandName(band)), [ editor,
			E('div', { 'class': 'right' }, [ E('button', {
				'class': 'cbi-button cbi-button-action', type: 'button',
				click: function() { ui.hideModal(); if (trigger) trigger.focus(); }
			}, [ _('Done') ]) ])
		], 'cbi-modal');
		ui.tabs.initTabGroup(editor.querySelector('.cbi-tabcontainer').children);
		if (field) {
			editor.querySelector('li[data-tab="advanced"] > a').click();
			field.reportValidity();
		}
	},
	saveNextBoot: function() { return this.saveProfile(false); },
	saveAndApply: function() { return this.saveProfile(true); },
	saveProfile: function(apply) {
		var self = this, shared = this.fields.shared_credentials.checked;
		var values = { revision: this.status.revision, country: this.fields.country.value, shared_credentials: Number(shared) };
		[ '2g', '5g' ].forEach(function(band) {
			var credentials = shared ? '5g' : band;
			var security = self.fields['security_' + credentials].value;
			values['ssid_' + band] = self.fields['ssid_' + credentials].value;
			values['security_' + band] = security;
			values['password_' + band] = security === 'open' || (shared && band === '2g') ? '' : self.fields['password_' + band].value;
			values['channel_' + band] = Number(self.fields['channel_' + band].value);
			values['width_' + band] = Number(self.fields['width_' + band].value);
			values['ap_mode_' + band] = self.fields['ap_mode_' + band].value;
			values['hidden_' + band] = Number(self.fields['hidden_' + band].checked);
			values['isolate_' + band] = Number(self.fields['isolate_' + band].checked);
			values['max_clients_' + band] = self.fields['max_clients_' + band].valueAsNumber;
			values['tx_power_' + band] = self.fields['tx_power_' + band].valueAsNumber;
		});
		for (var band of [ '2g', '5g' ]) {
			var ssid = values['ssid_' + band], password = values['password_' + band];
			if (!values['channel_' + band]) {
				ui.addNotification(null, E('p', {}, [ _('Choose an available channel and width for both bands.') ]), 'error');
				return;
			}
			for (var key of [ 'max_clients_', 'tx_power_' ]) {
				var field = this.fields[key + band];
				if (!field.checkValidity()) {
					this.editRadio(band, field);
					return;
				}
			}
			if (shared && band === '2g')
				continue;
			if (!values['security_' + band]) {
				this.editRadio(band, this.fields['security_' + band]);
				ui.addNotification(null, E('p', {}, [ _('Choose a supported security mode for this network.') ]), 'error');
				return;
			}
			if (!ssid || new TextEncoder().encode(ssid).length > 32 || /[\x00-\x1f\x7f]/.test(ssid)) {
				ui.addNotification(null, E('p', {}, [ _('SSID must be 1–32 UTF-8 bytes without control characters.') ]), 'error');
				return;
			}
			if (values['security_' + band] === 'open')
				continue;
			if (password && (password.length < 8 || password.length > 63 || /[^\x20-\x7e]/.test(password))) {
				ui.addNotification(null, E('p', {}, [ _('Password must be 8–63 printable ASCII characters.') ]), 'error');
				return;
			}
			var previousSecurity = this.status['security_' + band];
			var previousSsid = this.status['ssid_' + band];
			if (!password && previousSsid && ssid !== previousSsid &&
				(previousSecurity === 'wpa' || previousSecurity === 'wpa2')) {
				this.fields['password_' + band].focus();
				ui.addNotification(null, E('p', {}, [ _('Re-enter the current Wi-Fi password to keep it with the new SSID, or enter a new one.') ]), 'error');
				return;
			}
			if (!password && (previousSecurity === 'open' || previousSecurity === 'wpa3' ||
				previousSecurity === 'wpa2wpa3' || ssid !== this.status['ssid_' + band])) {
				ui.addNotification(null, E('p', {}, [ _('Enter a password for the selected security mode and network name.') ]), 'error');
				return;
			}
		}
		this.submitting = true;
		this.updateButtons();
		var request = apply ? this.callApply : this.callSave;
		return request.apply(this, saveFields.map(function(name) { return values[name]; })).then(function(result) {
			if (!result.ok) throw new Error(result.error || _('Could not save settings.'));
			for (var band of [ '2g', '5g' ]) {
				self.fields['ssid_' + band].value = result['ssid_' + band];
				self.fields['security_' + band].value = result['security_' + band];
				self.fields['password_' + band].value = '';
			}
			self.fields.shared_credentials.checked = Boolean(result.shared_credentials);
			self.refreshCredentialFields();
			self.updateStatus(result);
		}).catch(function(err) {
			ui.addNotification(null, E('p', {}, [ String(err.message || err) ]), 'error');
		}).finally(function() { self.submitting = false; self.updateButtons(); });
	},
	render: function(status) {
		this.status = status;
		this.fields = {};
		this.live = {};
		this.editors = {};
		this.passwordRows = {};
		var self = this;
		this.banner = E('div', { 'class': status.pending ? 'alert-message warning' : 'alert-message notice', 'role': 'status' }, [ this.message(status) ]);
		var sections = [ E('h2', {}, [ _('Wi-Fi') ]),
			status.ok ? this.banner : E('p', { 'class': 'alert-message error' }, [ status.error || _('Settings are unavailable.') ]) ];
		var overview = E('tbody');
		sections.push(E('div', { 'class': 'cbi-section' }, [
			E('h3', {}, [ _('Wireless Overview') ]),
			E('table', { 'class': 'table cbi-section-table' }, [
				tableHead(status.ok ? [ _('Radio'), _('Status'), _('Actions') ] : [ _('Radio'), _('Status') ]),
				overview
			])
		]));
		if (status.ok) {
			var countries = Object.keys(status.country_channels).sort();
			var names = typeof Intl.DisplayNames === 'function' ? new Intl.DisplayNames(undefined, { type: 'region' }) : null;
			var country = this.fields.country = E('select', { 'class': 'cbi-input-select', 'aria-label': _('Country code'),
				'change': function() { self.refreshChannels(false); } }, countries.map(function(code) {
				var name = names && names.of(code);
				return E('option', { value: code }, [ name && name !== code ? _('%s (%s)').format(name, code) : code ]);
			}));
			country.value = status.country;
			var shared = this.fields.shared_credentials = E('input', { type: 'checkbox',
				checked: status.shared_credentials ? '' : null, 'aria-label': _('Use the same name and password on both bands'),
				'change': function() { self.refreshCredentialFields(); } });
			sections.push(E('div', { 'class': 'cbi-section' }, [
				E('h3', {}, [ _('Shared Settings') ]),
				row(_('Country code'), country, _('Choose the country where this router operates. Use Save and reboot. Some channels are for indoor use.')),
				row(_('Share credentials across bands'), shared, _('Use the 5 GHz name, security and password for both bands.'))
			]));
		}
		radios.forEach(function(radio) {
			var band = radio.band;
			var live = self.live[band] = E('div', {}, [ E('em', {}, [ _('Loading Wi-Fi status…') ]) ]);
			var cells = [
				E('td', { 'class': 'td middle', 'data-title': _('Radio') }, [ E('span', { 'class': 'ifacebadge' }, [
					E('img', { src: L.resource('icons/wifi.svg'), alt: '' }),
					E('span', {}, [ ' ', bandName(band), ' (', radio.dev, ')' ])
				]) ]),
				E('td', { 'class': 'td middle', 'data-title': _('Status') }, [ live ])
			];
			if (status.ok)
				cells.push(E('td', { 'class': 'td middle cbi-section-actions' }, [
					E('button', {
						'class': 'cbi-button cbi-button-action important', type: 'button',
						'aria-label': _('Edit %s network').format(bandName(band)),
						click: function() { self.editRadio(band); }
					}, [ _('Edit') ])
				]));
			overview.appendChild(E('tr', { 'class': 'tr cbi-section-table-row' }, cells));
			if (!status.ok)
				return;
			var ssid = self.fields['ssid_' + band] = E('input', { 'class': 'cbi-input-text', 'type': 'text', 'value': status['ssid_' + band], 'autocomplete': 'off', 'aria-label': _('SSID') });
			var password = self.fields['password_' + band] = E('input', { 'class': 'cbi-input-password', 'type': 'password', 'value': '', 'autocomplete': 'new-password', 'maxlength': 63, 'aria-label': _('Password') });
			var passwordRow = self.passwordRows[band] = row(_('Password'), password, _('Leave blank to keep the current password when the SSID and security stay the same. For a WPA/WPA2 rename, re-enter the current password or choose a new one.'));
			var security = self.fields['security_' + band] = E('select', { 'class': 'cbi-input-select', 'aria-label': _('Security'),
				'change': function() { self.refreshCredentialFields(); } }, [
				E('option', { value: 'open' }, [ _('Open (no password)') ]),
				E('option', { value: 'wpa' }, [ _('WPA-Personal (CCMP)') ]),
				E('option', { value: 'wpa2' }, [ _('WPA2-Personal (CCMP)') ])
			]);
			var savedSecurity = status['security_' + band] || 'wpa2';
			security.value = savedSecurity;
			if (security.selectedIndex < 0) {
				security.prepend(E('option', { value: '', disabled: '', hidden: '' }, [ _('Saved security mode unavailable') ]));
				security.value = '';
			}
			var credentials = E('div', {}, [ row(_('SSID'), ssid),
				row(_('Security'), security, _('Use Save and reboot to change the security mode.')), passwordRow ]);
			var credentialPane = [ credentials ];
			if (band === '2g') {
				self.credentials2g = credentials;
				self.sharedNote2g = E('p', {}, [ _('This network uses the 5 GHz credentials.') ]);
				credentialPane.push(self.sharedNote2g);
			}
			var channel = self.fields['channel_' + band] = E('select', { 'class': 'cbi-input-select', 'aria-label': _('Channel') });
			var hidden = self.fields['hidden_' + band] = E('input', { type: 'checkbox', checked: status['hidden_' + band] === 1 ? '' : null, 'aria-label': _('Hide SSID') });
			var isolate = self.fields['isolate_' + band] = E('input', { type: 'checkbox', checked: status['isolate_' + band] === 1 ? '' : null, 'aria-label': _('Isolate clients') });
			var max = self.fields['max_clients_' + band] = E('input', { type: 'number', min: 0, max: 256, step: 1, required: '', value: status['max_clients_' + band] || 0, 'aria-label': _('Maximum clients') });
			var power = self.fields['tx_power_' + band] = E('input', { type: 'number', min: 1, max: 20, step: 1, required: '', value: status['tx_power_' + band] || 10, 'aria-label': _('Transmit power') });
			var width = self.fields['width_' + band] = E('select', { 'class': 'cbi-input-select', 'aria-label': _('Channel width'),
				'change': function() { self.refreshChannels(false); } },
				(band === '5g' ? [ 20, 40, 80, 160 ] : [ 20, 40 ]).map(function(mhz) {
					return E('option', { value: String(mhz) }, [ _('%s MHz').format(mhz) ]);
				}));
			width.value = String(status['width_' + band] || 20);
			var modes = [ [ 'auto', _('Driver default') ],
				[ 'legacy', band === '2g' ? _('Legacy (802.11b/g)') : _('Legacy (802.11a)') ],
				[ '11n', _('Wi-Fi 4 (802.11n)') ], [ '11ax', _('Wi-Fi 6 (802.11ax)') ] ];
			if (band === '5g') modes.splice(3, 0, [ '11ac', _('Wi-Fi 5 (802.11ac)') ]);
			var mode = self.fields['ap_mode_' + band] = E('select', { 'class': 'cbi-input-select', 'aria-label': _('AP mode'),
				'change': function() { self.refreshChannels(false); } },
				modes.map(function(choice) { return E('option', { value: choice[0] }, [ choice[1] ]); }));
			mode.value = status['ap_mode_' + band] || 'auto';
			self.editors[band] = E('div', { 'data-section-id': 'cudy-wifi-' + band }, [
				E('div', { 'class': 'cbi-tabcontainer' }, [
					E('div', { 'data-tab': 'general', 'data-tab-title': _('General Setup'), 'data-tab-active': 'true' }, [
						row(_('AP mode'), mode, _('Use Save and reboot to change the Wi-Fi standard.')),
						row(_('Channel'), channel, _('Use Save and reboot to change the channel.')),
						row(_('Channel width'), width, band === '5g' ?
							_('80 and 160 MHz require Driver default mode and a full channel block permitted in your country. On channel 36, Save & Apply supports 40 ↔ 80 ↔ 160 MHz one step at a time when 2.4 GHz uses 20 MHz in Driver default mode. Apply the width by itself. Both APs briefly disconnect. Use Save and reboot for other radio changes.') :
							_('Use Save and reboot. Legacy mode uses 20 MHz.'))
					]),
					E('div', { 'data-tab': 'security', 'data-tab-title': _('Wireless Security') }, credentialPane),
					E('div', { 'data-tab': 'advanced', 'data-tab-title': _('Advanced Settings') }, [
						row(_('Transmit power'), power, _('Request 1–20 dBm. The default is 10 dBm. Check the local radiated power limit before increasing this value. Radiated power also depends on antenna gain.')),
						row(_('Hide SSID'), hidden),
						row(_('Isolate clients'), isolate, _('Block direct traffic between clients on this access point.')),
						row(_('Maximum clients'), max, _('Enter 0 to use the default limit.'))
					])
				])
			]);
		});
		this.stations = E('tbody', {}, [ stationMessage(_('Loading station status…')) ]);
		this.stationColumns = [ _('Network'), _('MAC address'), _('Signal'),
			_('AP → client link rate'), _('Client → AP link rate') ];
		sections.push(E('div', { 'class': 'cbi-section' }, [
			E('h3', {}, [ _('Associated Stations') ]),
			E('table', { 'class': 'table assoclist', id: 'wifi_assoclist_table' }, [
				tableHead(this.stationColumns), this.stations
			])
		]));
		if (status.ok) {
			this.refreshCredentialFields();
			this.refreshChannels(true);
			this.button = E('button', { 'class': 'cbi-button cbi-button-save', 'type': 'button',
				'click': ui.createHandlerFn(this, 'saveNextBoot') }, [ _('Save') ]);
			this.applyButton = E('button', { 'class': 'cbi-button cbi-button-apply important', 'type': 'button',
				'click': ui.createHandlerFn(this, 'saveAndApply') }, [ _('Save & Apply') ]);
			this.updateStatus(status);
			sections.push(E('div', { 'class': 'cbi-page-actions' }, [ this.applyButton, ' ', this.button ]));
			poll.add(this.refreshApply.bind(this), 5);
		}
		poll.add(this.refreshRadios.bind(this), 10);
		return E('div', {}, sections);
	},
	handleSave: null,
	handleSaveApply: null,
	handleReset: null
});
