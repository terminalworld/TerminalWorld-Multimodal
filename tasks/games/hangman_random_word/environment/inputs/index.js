const crypto = require('crypto');
const fs = require('fs');
const readline = require('readline');

const words = require('./words.json').words;
const RESULT_PATH = '/workspace/result.json';
const seed = crypto.randomBytes(4).readUInt32LE(0);

function seededRandom(value) {
  let state = value >>> 0;
  return () => {
    state += 0x6D2B79F5;
    let item = state;
    item = Math.imul(item ^ (item >>> 15), item | 1);
    item ^= item + Math.imul(item ^ (item >>> 7), item | 61);
    return ((item ^ (item >>> 14)) >>> 0) / 4294967296;
  };
}

function visiblePattern(word, guessed) {
  return [...word].map(letter => letter === ' ' || guessed.has(letter) ? letter : '_').join('');
}

if (process.argv.includes('--self-test')) {
  const guessed = new Set(['a', 'd']);
  if (visiblePattern('aardvark', guessed) !== 'aa_d_a__') process.exit(1);
  process.exit(0);
}

const random = seededRandom(seed);
const word = words[Math.floor(random() * words.length)].toLowerCase();
const guessed = new Set([word[0], word[word.length - 1]]);
let lives = 8;
let completed = false;
let won = false;
let message = 'Guess one lowercase English letter.';

function pattern() {
  return visiblePattern(word, guessed);
}

function writeResult() {
  fs.writeFileSync(RESULT_PATH, JSON.stringify({
    seed,
    word,
    pattern: pattern(),
    guessed: [...guessed].sort(),
    lives,
    completed,
    won,
  }, null, 2) + '\n');
}

function gallows() {
  const missed = 8 - lives;
  return [
    ' +---+',
    ' |   |',
    ` ${missed >= 1 ? 'O' : ' '}   |`,
    ` ${missed >= 4 ? '/' : ' '}${missed >= 2 ? '|' : ' '}${missed >= 5 ? '\\' : ' '}  |`,
    ` ${missed >= 6 ? '/' : ' '} ${missed >= 7 ? '\\' : ' '}  |`,
    '     |',
    '=======',
  ].join('\n');
}

function draw() {
  process.stdout.write('\x1b[2J\x1b[H');
  console.log('\x1b[92m============= HANGMAN =============\x1b[0m');
  console.log(gallows());
  console.log(`\nLives: ${lives}/8`);
  console.log(`Played letters: ${[...guessed].sort().join(', ')}`);
  console.log(`\n${[...pattern()].join(' ')}`);
  console.log(`\n${message}`);
  if (!completed) process.stdout.write('Guess letter: ');
}

function endGame() {
  completed = true;
  won = !pattern().includes('_');
  message = won ? '\x1b[92mHANGMAN WON\x1b[0m' : '\x1b[91mHANGMAN LOST\x1b[0m';
  writeResult();
  draw();
  console.log(`Word: ${word}`);
  console.log(`Lives remaining: ${lives}/8`);
  console.log('Leave this completed screen running for submission.');
  input.close();
  setInterval(() => {}, 60000);
}

writeResult();
draw();
const input = readline.createInterface({ input: process.stdin, output: process.stdout });
input.on('line', raw => {
  const letter = raw.trim().toLowerCase();
  if (!/^[a-z]$/.test(letter)) {
    message = 'Invalid input: enter one lowercase English letter.';
  } else if (guessed.has(letter)) {
    message = `The letter ${letter} was already played.`;
  } else {
    guessed.add(letter);
    if (word.includes(letter)) message = `${letter} occurs in the word.`;
    else {
      lives--;
      message = `${letter} is not in the word.`;
    }
  }
  writeResult();
  if (!pattern().includes('_') || lives === 0) endGame();
  else draw();
});
