const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {readFileSync} = require('node:fs');

const source = readFileSync('app/static/js/books/reader_selection.js', 'utf8');
const rule = vm.runInNewContext(source.slice(source.indexOf('const MAX_EXPRESSION_WORDS'),
    source.indexOf('    const reader =')) + '\nisShortExpression');

test('non-dictionary browser candidates must have two to four words and no interior sentence ending', () => {
    for (const phrase of ['small cats', 'one two three four', "needn't go", 'They go now!”']) {
        assert.equal(rule(phrase), true, phrase);
    }
    for (const phrase of ['word', 'one two three four five', 'Go now. Wait here.', 'Now… then leave']) {
        assert.equal(rule(phrase), false, phrase);
    }
});
