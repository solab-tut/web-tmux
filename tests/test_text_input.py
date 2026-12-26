"""Check how replaced text (iOS dictation) is turned into terminal input.

Run with Node.js or GJS (SpiderMonkey); no browser or live server is needed.
"""
from pathlib import Path
import json
import shutil
import subprocess
import unittest


APP = (Path(__file__).resolve().parent.parent / 'static/app.js').read_text()
JS = shutil.which('node') or shutil.which('nodejs') or shutil.which('gjs')


def function(name):
    start = APP.index(f'function {name}(')
    return APP[start:APP.index('\n}', start) + 2]


@unittest.skipUnless(JS, 'requires Node.js or GJS')
class TextReplacementInputTest(unittest.TestCase):
    def replacement(self, replaced, data):
        code = function('textReplacementInput') + f"""
print(JSON.stringify(textReplacementInput({json.dumps(replaced)}, {json.dumps(data)})));
"""
        if Path(JS).name != 'gjs':
            code = 'const print = console.log;\n' + code
        flag = '-c' if Path(JS).name == 'gjs' else '-e'
        result = subprocess.run([JS, flag, code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_a_longer_guess_sends_only_the_new_tail(self):
        self.assertEqual(self.replacement('音声', '音声入力'), '入力')
        self.assertEqual(self.replacement('he', 'hello'), 'llo')

    def test_the_same_guess_sends_nothing(self):
        self.assertEqual(self.replacement('hello', 'hello'), '')

    def test_a_changed_guess_deletes_back_to_where_it_differs(self):
        self.assertEqual(self.replacement('音声入路', '音声入力'), '\x7f力')
        self.assertEqual(self.replacement('です', 'でした。'), '\x7fした。')

    def test_characters_outside_the_bmp_count_once(self):
        self.assertEqual(self.replacement('𠮷野', '𠮷田'), '\x7f田')
        self.assertEqual(self.replacement('𠮷', '吉'), '\x7f吉')


@unittest.skipUnless(JS, 'requires Node.js or GJS')
class KeyCode229Test(unittest.TestCase):
    def sent(self, steps):
        """Run `steps` against the guard and return what reaches the pane."""
        code = function('textReplacementInput') + function('guardKeyCode229') + f"""
const listeners = {{}};
const textarea = {{ value: '' }};
const sent = [];
const key = guardKeyCode229({{
  textarea,
  element: {{ addEventListener: (type, fn) => {{ listeners[type] = fn; }} }},
  scrollToBottom: () => {{}},
}}, (data) => sent.push(data));
const down = (keyCode) => key({{ type: 'keydown', keyCode }});
const up = () => key({{ type: 'keyup' }});
const input = (value, isComposing) => {{
  textarea.value = value;
  listeners.input({{ target: textarea, isComposing, stopImmediatePropagation: () => {{}} }});
}};
{steps}
print(JSON.stringify(sent));
"""
        if Path(JS).name != 'gjs':
            code = 'const print = console.log;\n' + code
        flag = '-c' if Path(JS).name == 'gjs' else '-e'
        result = subprocess.run([JS, flag, code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_text_inserted_after_the_keydown_is_sent(self):
        self.assertEqual(self.sent("down(229); input('a'); up(); down(229); input('al'); up();"),
                         ['a', 'l'])

    def test_deletion_and_line_break(self):
        self.assertEqual(self.sent("textarea.value = 'ab'; down(229); input('a'); up();"
                                   "down(229); input('a\\n'); up();"),
                         ['\x7f', '\r'])

    def test_deletions_without_a_229_key_are_sent(self):
        steps = """textarea.value = 'かんじ'; down(8);
for (const value of ['かん', 'か']) {
  listeners.beforeinput({ target: textarea, inputType: 'deleteContentBackward' });
  input(value);
}
up();"""
        self.assertEqual(self.sent(steps), ['\x7f', '\x7f'])

    def test_compositions_and_other_keys_are_left_to_xterm(self):
        self.assertEqual(self.sent("down(229); listeners.compositionstart(); input('あ');"
                                   "up(); down(65); input('あa'); up(); input('あab');"), [])


if __name__ == '__main__':
    unittest.main()
