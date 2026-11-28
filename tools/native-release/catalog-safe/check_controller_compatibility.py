"""Read-only source checks for a proposed two-file controller transition.

The predecessor SHA is the observed installed generation. These checks do not
fence runtime processes, verify the live host, or perform an installation.
"""
import ast
import copy
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[3]
BASE = '24b35fb10ced2b9b9d68462894dccd662628c749'
NEW_INVENTORY = '936b9dbf08faf800f787d35217b67368c16a0fd74ac0eefb3268752c6d3954fe'


def predecessor(path):
    return subprocess.run(['git', 'show', BASE + ':' + path], cwd=ROOT, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout


def dump(node):
    return ast.dump(node, include_attributes=False)


def successors(tree):
    matches = [node for node in tree.body if isinstance(node, ast.Assign) and
               any(isinstance(target, ast.Name) and target.id == 'MARKET_REPORT_SUCCESSORS'
                   for target in node.targets)]
    if len(matches) != 1 or not isinstance(matches[0].value, ast.Tuple):
        raise ValueError('Expected one pinned successor tuple')
    return matches[0].value


def check_cd():
    path = 'tools/native-release/cd.py'
    before = ast.parse(predecessor(path))
    after = ast.parse((ROOT / path).read_text(encoding='utf-8'))
    old, new = successors(before), successors(after)
    old_values, new_values = ast.literal_eval(old), ast.literal_eval(new)
    if new_values != (*old_values, NEW_INVENTORY):
        raise ValueError('Unexpected controller inventory transition')
    new.elts.pop()
    if dump(before) != dump(after):
        raise ValueError('Controller changes extend beyond the appended inventory')


_OLD_STOP = dump(ast.parse('if host.props()["ActiveState"] not in ("inactive", "failed"):\n    host.stop()').body[0])
_CALL = dump(ast.parse('_portal_quiescent(host)').body[0])


class ComparableRestore(ast.NodeTransformer):
    def __init__(self):
        self.calls = 0
        self.recovery_stop = 0
        self.compatibility = 0
        self.extra_import = 0

    def visit_ImportFrom(self, node):
        if node.module == 'release_host':
            aliases = [a for a in node.names if a.name == 'unit_properties']
            self.extra_import += len(aliases)
            node.names = [a for a in node.names if a.name != 'unit_properties']
        return node

    def visit_FunctionDef(self, node):
        if node.name == '_portal_quiescent':
            self.compatibility += 1
            return None
        return self.generic_visit(node)

    def visit_Expr(self, node):
        if dump(node) == _CALL:
            self.calls += 1
            return None
        return node

    def visit_If(self, node):
        if dump(node) == _OLD_STOP:
            self.recovery_stop += 1
            return node.body[0]
        return self.generic_visit(node)


def check_restore():
    path = 'tools/yandex-backup/restore_controller.py'
    before = ast.parse(predecessor(path))
    after = ast.parse((ROOT / path).read_text(encoding='utf-8'))
    for name in ('activate', 'recover'):
        function = next(node for node in after.body if isinstance(node, ast.FunctionDef) and node.name == name)
        if sum(isinstance(node, ast.Expr) and dump(node) == _CALL for node in ast.walk(function)) != 1:
            raise ValueError('Restore barrier must be called once in each restore path')
    old_normalizer, new_normalizer = ComparableRestore(), ComparableRestore()
    old = old_normalizer.visit(copy.deepcopy(before))
    new = new_normalizer.visit(copy.deepcopy(after))
    if ((old_normalizer.recovery_stop, old_normalizer.calls, old_normalizer.compatibility, old_normalizer.extra_import)
            != (1, 0, 0, 0) or
        (new_normalizer.recovery_stop, new_normalizer.calls, new_normalizer.compatibility, new_normalizer.extra_import)
            != (0, 2, 1, 1) or dump(old) != dump(new)):
        raise ValueError('Restore changes extend beyond the reviewed stop and quiescence changes')

    host = ast.parse((ROOT / 'tools/native-release/release_host.py').read_text(encoding='utf-8'))
    host_class = next(node for node in host.body if isinstance(node, ast.ClassDef) and node.name == 'Host')
    original = next(node for node in host_class.body if isinstance(node, ast.FunctionDef) and node.name == 'portal_quiescent')
    fallback = next(node for node in after.body if isinstance(node, ast.FunctionDef) and node.name == '_portal_quiescent')
    expected_dispatch = ast.parse('current = getattr(host, "portal_quiescent", None)\n'
                                  'if callable(current):\n    return current()').body
    expected_args = ast.parse('def f(host):\n    pass').body[0].args
    if (dump(fallback.args) != dump(expected_args) or fallback.decorator_list or fallback.returns is not None or
            dump(ast.Module(body=fallback.body[1:3], type_ignores=[])) !=
            dump(ast.Module(body=expected_dispatch, type_ignores=[]))):
        raise ValueError('Unexpected previous-host compatibility dispatch')
    # After its optional-method dispatch the compatibility fallback must be
    # structurally identical to the already tested Host implementation.
    class RenameSelf(ast.NodeTransformer):
        def visit_Name(self, node):
            if node.id == 'self': node.id = 'host'
            return node
    expected = [RenameSelf().visit(copy.deepcopy(node)) for node in original.body[1:]]
    if dump(ast.Module(body=expected, type_ignores=[])) != dump(ast.Module(body=fallback.body[3:], type_ignores=[])):
        raise ValueError('Previous-host quiescence differs from the tested implementation')


if __name__ == '__main__':
    check_cd()
    check_restore()
    print('PASS source compatibility: appended inventory and targeted restore barrier only')
