"""验证本地来源端的读取协议和演练资料格式。"""
import json
from threading import Thread
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import urlopen
from http.server import ThreadingHTTPServer

import exchange

EXPECTED_SOURCES = ('clock_anchors', 'collection', 'custody', 'field_labels', 'independent_evidence', 'intake', 'reviewers', 'shifts')


class SourcesTest(TestCase):
    def test_documents_are_nonempty_and_records_share_fields(self):
        self.assertCountEqual(exchange.sources(), EXPECTED_SOURCES)
        for source in exchange.sources():
            with self.subTest(source=source):
                records = exchange.read(source)
                self.assertIsInstance(records, list)
                self.assertTrue(records)
                for item in records:
                    self.assertEqual(records[0].keys(), item.keys())

    def test_unknown_source_rejected(self):
        with self.assertRaises(KeyError):
            exchange.read("../README")

    def test_http_delivers_the_same_source(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), exchange.PeerHandler) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            self.addCleanup(worker.join)
            self.addCleanup(server.shutdown)
            base = f"http://127.0.0.1:{server.server_address[1]}"
            with urlopen(base + "/sources", timeout=3) as response:
                names = json.load(response)
                self.assertEqual(names, exchange.sources())
            with urlopen(base + "/sources/" + names[0], timeout=3) as response:
                self.assertEqual(json.load(response), exchange.read(names[0]))
            with self.assertRaises(HTTPError) as error:
                urlopen(base + "/sources/unknown", timeout=3)
            error.exception.close()
            self.assertEqual(error.exception.code, 404)
            server.shutdown()
