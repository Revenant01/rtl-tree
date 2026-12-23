"""Run with: python3 -m unittest"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'rtl_tree.py')
LEAF = 'module leaf(input a); endmodule\n'


def run(files, *args, env=None):
    """Run the tool on {filename: source}; return (stdout lines, stderr)."""
    if isinstance(files, str):
        files = {'a.sv': files}
    with tempfile.TemporaryDirectory() as d:
        for name, src in files.items():
            path = os.path.join(d, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as fh:
                fh.write(src)
        p = subprocess.run([sys.executable, TOOL, d, '-q', *args],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=20, env=dict(os.environ, **(env or {})))
    err = p.stderr.decode('utf-8')
    assert p.returncode == 0, err
    return p.stdout.decode('utf-8').splitlines(), err


def tree(files, *args):
    return run(files, '--no-files', *args)[0]


class TestParser(unittest.TestCase):
    def check_top(self, body, *expected, extra=''):
        """`top` containing body must have exactly these 'inst : mod' rows."""
        out = tree(LEAF + extra + 'module top;\n' + body + '\nendmodule',
                   '--top', 'top')
        self.assertEqual([l[4:] for l in out[1:]], list(expected))

    def test_comma_separated(self):
        self.check_top('leaf u1(.a(1)), u2(.a(0));', 'u1 : leaf', 'u2 : leaf')

    def test_parameters(self):
        self.check_top('leaf #(.W(4)) u1(.a(1)); leaf #8 u2(.a(1));'
                       "leaf #8'd4 u3(.a(1)); leaf #W u4(.a(1));",
                       *['u%d : leaf' % i for i in range(1, 5)])

    def test_arrays_escaped_portless(self):
        self.check_top('leaf u1[1:0][3:0](.a(1)); leaf \\u2[0] (.a(1));'
                       'leaf u3;', 'u1 : leaf', '\\u2[0] : leaf', 'u3 : leaf')

    def test_generate(self):
        self.check_top('if (A) begin : g leaf u1(.a(1)); end : g '
                       'BUFG u2(.a(1)); case (B) 0: leaf u3(.a(1)); '
                       'default: BUFG u4(.a(1)); endcase',
                       'u1 : leaf', 'u2 : BUFG  [undefined]', 'u3 : leaf',
                       'u4 : BUFG  [undefined]')

    def test_not_instances(self):
        self.check_top('''
            `define M leaf bad(.a(1));
            // leaf bad(.a(1));
            my_t x; my_t y, z;
            function my_t f(input a); return g(a); endfunction
            function automatic pkg::my_t h(input a); endfunction
            sequence s(a); a; endsequence
            and g1(o, a, b); xnor g2(o, a, b);
            always begin : lbl do_it(1); end : lbl
            always begin : lbl2 c_fn(1, 2); end
            always begin : lbl3
              c_fn (1); end
            if (A) begin : lbl4 $error("x"); end
            initial begin
              `ifdef DEBUG
              do_it(1);
              `endif
              $display("leaf bad(.a(1));");
            end
            bind leaf leaf bad(.a(1));''')

    def test_ifdef_before_undefined(self):
        self.check_top('`ifdef X\nBUFG u1(.a(1));\n`else\nleaf u1(.a(1));\n'
                       '`endif', 'u1 : BUFG  [undefined]', 'u1 : leaf')

    def test_interface(self):
        self.check_top('bus_if u1(.clk(1)); virtual interface bus_if v;',
                       'u1 : bus_if',
                       extra='interface bus_if(input clk); endinterface\n'
                             'module m(interface b); endmodule\n')

    def test_module_automatic(self):
        self.assertEqual(tree('module automatic top; endmodule'), ['top'])

    def test_ifdef_headers(self):
        self.assertEqual(
            tree(LEAF + '`ifdef A\nmodule top(a);\n`else\nmodule top(b);\n'
                 '`endif\nleaf u(.a(1));\nendmodule'), ['top', '└── u : leaf'])


class TestHierarchy(unittest.TestCase):
    REC = ('module rec; if (N) begin rec l(); rec r(); end endmodule\n'
           'module top; rec u(); endmodule')

    def test_recursive(self):
        self.assertEqual(tree(self.REC), [
            'top', '└── u : rec', '    ├── l : rec  [recursive]',
            '    └── r : rec  [recursive]'])
        self.assertEqual(run(self.REC, '--where', 'rec')[0],
                         ['top.u', 'top.u.l', 'top.u.r'])
        self.assertEqual(len(run(self.REC, '--mermaid')[0]), 5)
        run(self.REC, '--block', '--depth', '50')
        json.loads('\n'.join(run(self.REC, '--json')[0]))

    def test_recursive_module_can_be_top(self):
        self.assertEqual(tree('module rec; rec u(); endmodule\n' + LEAF),
                         ['rec', '└── u : rec  [recursive]', 'leaf'])

    def test_duplicate_definition(self):
        src = LEAF + 'module top; leaf u(.a(1)); endmodule'
        out, err = run({'a.sv': src, 'b.sv': src}, '--no-files')
        self.assertEqual(out, ['top', '└── u : leaf'])
        self.assertIn('warning: top redefined', err)

    def test_ip_directory_is_scanned(self):
        self.assertEqual(tree({'ip/a.v': LEAF}), ['leaf'])

    def test_depth(self):
        src = LEAF + ('module mid; leaf u(.a(1)); endmodule\n'
                      'module top; mid m(); endmodule')
        self.assertEqual(tree(src, '--depth', '1'), ['top', '└── m : mid'])
        flat = run(src, '--block', '--depth', '1')[0]
        self.assertNotIn('leaf', ''.join(flat))
        self.assertIn('│ mid  [+1] │', '\n'.join(flat))
        full = '\n'.join(run(src, '--block', '--depth', '0')[0])
        self.assertIn('│ leaf │', full)
        self.assertNotIn('[+', full)

    def test_line_numbers_and_list(self):
        src = '/* a\nb */\n`define X \\\n  y\n' + LEAF + \
              'module top; leaf u(.a(1)); BUFG b(); endmodule'
        out = run(src, '--list')[0]
        self.assertTrue(out[0].endswith('a.sv:5'), out)
        self.assertTrue(out[2].endswith('[undefined]'), out)
        self.assertEqual(run(src, '--where', 'BUFG')[0], ['top.b'])

    def test_color(self):
        src = LEAF + ('module mid; leaf u(.a(1)); BUFG b(); endmodule\n'
                      'module top; mid m(); mid n(); endmodule')
        strip = lambda ls: [re.sub('\033\\[[0-9;]*m', '', l) for l in ls]
        for mode in (['--no-files'], ['--block'], ['--block', '--depth', '1']):
            plain = run(src, *mode)[0]
            colored = run(src, '--color', 'always', *mode)[0]
            self.assertIn('\033[', ''.join(colored))
            self.assertEqual(strip(colored), plain)
        self.assertNotIn('\033[', ''.join(run(src, '--color', 'always',
                                               '--json')[0]))

    def test_quiet_and_encoding(self):
        out, err = run(LEAF + 'module top; leaf u(.a(1)); endmodule',
                       '--no-files', env={'PYTHONIOENCODING': 'cp1252'})
        self.assertEqual((out[1], err), ('└── u : leaf', ''))


if __name__ == '__main__':
    unittest.main()
