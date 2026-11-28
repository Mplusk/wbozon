import hashlib
import unittest

import content_factory_catalog_endpoint as endpoint


class EndpointAuthTests(unittest.TestCase):
    def setUp(self):
        self.token = 'a' * 43
        self.digest = hashlib.sha256(self.token.encode()).hexdigest().encode()
        self.env = {'REQUEST_METHOD': 'POST', 'PATH_INFO': endpoint.PATH,
                    'QUERY_STRING': '', 'CONTENT_LENGTH': '0', 'HTTP_HOST': '3dprinta.shop',
                    'HTTP_AUTHORIZATION': 'Bearer ' + self.token}

    def test_only_fixed_authenticated_empty_request_is_accepted(self):
        self.assertTrue(endpoint.authenticate(self.env, read_digest=lambda: self.digest))
        for key, value in (('REQUEST_METHOD', 'GET'), ('PATH_INFO', '/other'),
                           ('QUERY_STRING', 'x=1'), ('CONTENT_LENGTH', '1'),
                           ('HTTP_HOST', 'other.example'), ('HTTP_AUTHORIZATION', 'Bearer ' + 'b' * 43)):
            with self.subTest(key=key):
                self.assertFalse(endpoint.authenticate({**self.env, key: value}, read_digest=lambda: self.digest))

    def test_missing_or_corrupt_digest_fails_closed(self):
        for read_digest in (lambda: b'invalid', lambda: None):
            self.assertFalse(endpoint.authenticate(self.env, read_digest=read_digest))
        def unavailable(): raise OSError('private details')
        self.assertFalse(endpoint.authenticate(self.env, read_digest=unavailable))


if __name__ == '__main__':
    unittest.main()
