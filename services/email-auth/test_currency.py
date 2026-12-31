"""Ozon prices cannot assume a currency."""
import json
import unittest
from unittest.mock import patch
from portal import _provider_read as provider_read, render_preview
import test_portal

class CurrencyTests(unittest.TestCase):
    def test_ozon_does_not_gain_invented_currency(self):
        page=render_preview('ozon',{'items':[{'product_id':7,'currencyIsoCode4217':'RUB'}]},0)
        self.assertNotIn('Код валюты',page)
        self.assertNotIn('RUB',page)
