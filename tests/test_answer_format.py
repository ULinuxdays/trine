import unittest

from triolib.answer_format import extract_object, format_note, format_problem


class AnswerFormatTests(unittest.TestCase):
    def test_note(self):
        self.assertEqual(format_note({"type": "object", "required": ["x"]}),
                         'Your final message must be one JSON object that matches this JSON '
                         'Schema. Give only the object: no code fence and no other text.\n'
                         '{"type":"object","required":["x"]}')

    def test_extract(self):
        for text in ('{"a":1}', ' \n{"a":1}\n ', 'before {"a":1} after',
                     '{} \n```json\n{"a":1}\n```\n{}', '{}\n```\n{"a":1}\n```\n{}'):
            self.assertEqual(extract_object(text), {"a": 1}, text)
        for text in ('{} and {}', '[1]', '"string"', '', '\ud800', '[' * 100000 + ']' * 100000,
                     '{"x":NaN}', '\n```\njunk\n```\n```json\n{}\n```\n{}'):
            self.assertIsNone(extract_object(text))
        self.assertEqual(extract_object('{"x":"\ud800"}'), {"x": "\ud800"})

    def test_types(self):
        for name, good, bad in [('object', {}, []), ('array', [], {}), ('string', '', 1),
                                ('boolean', False, 0), ('integer', 2, True), ('integer', 0, 1.5),
                                ('number', 2.5, False), ('number', 1, '1'), ('null', None, ''),
                                (['null', 'string'], None, True)]:
            with self.subTest(name=name):
                self.assertIsNone(format_problem(good, {"type": name}))
                self.assertIsNotNone(format_problem(bad, {"type": name}))
        self.assertEqual(format_problem([], {"type": "object"}), "must be an object")

    def test_properties_and_items(self):
        schema = {"required": ["ok"], "properties": {
            "ok": {"type": "boolean"}, "issues": {"type": "array", "items": {"type": "string"}},
            "state": {"enum": ["good"]}}, "additionalProperties": False}
        self.assertIsNone(format_problem({"ok": True, "issues": ["a"], "state": "good"}, schema))
        for answer, reason in [({}, 'missing "ok"'), ({"ok": 1}, '"ok" must be a boolean'),
                               ({"ok": True, "issues": 1}, '"issues" must be a list'),
                               ({"ok": True, "issues": [3]}, '"issues" items must be strings'),
                               ({"ok": True, "secret": 0}, 'an unexpected key'),
                               ({"ok": True, "state": "secret"},
                                '"state" is not one of the allowed values')]:
            self.assertEqual(format_problem(answer, schema), reason)
        schema = {"additionalProperties": {"type": "integer"}}
        self.assertIsNone(format_problem({"x": 2}, schema))
        reason = format_problem({"unknown": "secret"}, schema)
        self.assertNotIn("unknown", reason)
        self.assertNotIn("secret", reason)

    def test_enum_distinguishes_booleans(self):
        self.assertIsNotNone(format_problem(True, {"enum": [1]}))
        self.assertIsNotNone(format_problem([True], {"enum": [[1]]}))
        self.assertIsNone(format_problem([1], {"enum": [[1.0]]}))

    def test_depth_and_junk(self):
        deep = {}
        for _ in range(55):
            deep = {"x": deep}
        self.assertEqual(format_problem(deep, {}), "nested too deeply")
        self.assertEqual(format_problem({}, deep), "nested too deeply")
        junk = {"type": [{}], "enum": 2, "items": [], "properties": [],
                "additionalProperties": 0, "required": [{}], "minimum": 10}
        for schema in (junk, None, "any", {"type": "unknown"}):
            for value in ({"x": 1}, [1], 2):
                self.assertIsNone(format_problem(value, schema))

    def test_short_safe_reason(self):
        reason = format_problem({}, {"required": ["\x00\x1b\n\x85" + "x" * 500]})
        self.assertLessEqual(len(reason), 200)
        self.assertTrue(reason.isprintable())
