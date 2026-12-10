from package_storage_recovery import sha512_crypt


def test_recovery_password_matches_sha512_crypt():
    assert sha512_crypt(b"example", b"test.salt0123456") == (
        b"$6$test.salt0123456$vnZlhgTZ3dciZv4szKVm5ug0r3ih3G7ZGPqtz5lbOA9Awe3h"
        b"9gqHQsRTatJ8LEwLAVjPzUNhnuA.1f9vf6rua0"
    )
