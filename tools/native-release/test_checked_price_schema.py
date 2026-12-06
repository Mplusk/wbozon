"""The deployment controller must recognize the migrated action journal."""
import ast
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / 'services' / 'email-auth'))
import market_actions


def schema_digest(statements):
    with sqlite3.connect(':memory:') as db:
        for statement in statements:
            db.execute(statement)
        rows = db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()
    return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()


class CheckedPriceSchemaTests(unittest.TestCase):
    def test_controller_accepts_both_predecessor_and_checked_journal(self):
        module = ast.parse((HERE / 'cd.py').read_text(encoding='utf-8'))
        allowed = next(ast.literal_eval(node.value) for node in module.body
                       if isinstance(node, ast.Assign) and any(
                           isinstance(target, ast.Name) and target.id == 'ACTION_SCHEMAS'
                           for target in node.targets))
        self.assertIn(schema_digest(market_actions.SCHEMA[:-1]), allowed)
        self.assertIn(schema_digest(market_actions.SCHEMA), allowed)
        self.assertNotEqual(schema_digest(market_actions.SCHEMA[:-1]), schema_digest(market_actions.SCHEMA))


if __name__ == '__main__':
    unittest.main()
