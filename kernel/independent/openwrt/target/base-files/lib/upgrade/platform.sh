# RAM-test target: persistent installation is not implemented.
platform_check_image() {
	echo 'This WR3600 build is for RAM testing; persistent firmware installation is not supported.' >&2
	return 1
}

platform_do_upgrade() {
	return 1
}
