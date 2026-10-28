const crypto = require('crypto');
const fs = require('fs');
const readline = require('readline');

const WIDTH = 30;
const HEIGHT = 15;
const SPEED = { max: 500, min: 80, step: 10 };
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

function computeSpeed(points) {
  return Math.max(SPEED.min, SPEED.max - points * SPEED.step);
}

if (process.argv.includes('--self-test')) {
  if (computeSpeed(0) !== 500 || computeSpeed(10) !== 400 || computeSpeed(100) !== 80) process.exit(1);
  process.exit(0);
}

const random = seededRandom(seed);
let mode = 'menu';
let snake = [];
let direction = 'up';
let food = null;
let score = 0;
let highScore = 0;
let foodsEaten = 0;
let paused = false;
let gameOver = false;
let reason = null;
let interval = null;

function color(text, code) {
  return `\x1b[${code}m${text}\x1b[0m`;
}

function writeResult() {
  fs.writeFileSync(RESULT_PATH, JSON.stringify({
    seed,
    mode,
    score,
    highScore,
    foodsEaten,
    snakeLength: snake.length,
    paused,
    gameOver,
    reason,
    speedMs: computeSpeed(score),
    direction,
    head: snake[0] || null,
    food,
  }, null, 2) + '\n');
}

function placeFood() {
  const empty = [];
  for (let y = 0; y < HEIGHT; y++) {
    for (let x = 0; x < WIDTH; x++) {
      if (!snake.some(([sx, sy]) => sx === x && sy === y)) empty.push({ x, y });
    }
  }
  food = empty.length ? empty[Math.floor(random() * empty.length)] : null;
}

function speedLabel() {
  const speed = computeSpeed(score);
  if (speed >= 420) return 'Slow';
  if (speed >= 330) return 'Medium';
  if (speed >= 240) return 'Fast';
  if (speed >= 150) return 'Very Fast';
  return 'Maximum';
}

function drawMenu() {
  process.stdout.write('\x1b[2J\x1b[H');
  console.log(color('=========================== SNAKE GAME ===========================', 96));
  console.log('\nUse arrow keys to steer. Eat red hearts, avoid walls and yourself.');
  console.log('Speed increases by 10ms for every point. P pauses during play.');
  console.log('\nS - Start Game');
  console.log('Q - Quit');
}

function drawGame() {
  process.stdout.write('\x1b[2J\x1b[H');
  const occupied = new Map(snake.map(([x, y], index) => [`${x},${y}`, index]));
  console.log('▉'.repeat(WIDTH * 3 + 2));
  for (let y = 0; y < HEIGHT; y++) {
    let line = '▉';
    for (let x = 0; x < WIDTH; x++) {
      const index = occupied.get(`${x},${y}`);
      if (index === 0) line += color(' ⬤ ', 93);
      else if (index !== undefined) line += color(' ⬤ ', 92);
      else if (food && food.x === x && food.y === y) line += color(' ❤ ', 91);
      else line += '   ';
    }
    console.log(`${line}▉`);
  }
  console.log('▉'.repeat(WIDTH * 3 + 2));
  console.log(`Score: ${score} | High Score: ${highScore} | Length: ${snake.length}`);
  console.log(`Speed: ${speedLabel()} (${computeSpeed(score)}ms) | ${paused ? 'PAUSED' : 'RUNNING'}`);
  console.log('Arrows steer | P pause | Q quit');
}

function drawGameOver() {
  process.stdout.write('\x1b[2J\x1b[H');
  console.log(color('================ GAME OVER ================', 91));
  console.log(`Reason: ${reason}`);
  console.log(`Final Score: ${score} | High Score: ${highScore} | Length: ${snake.length}`);
  console.log('\nR - Restart | M - Main menu | Q - Quit');
}

function draw() {
  if (mode === 'menu') drawMenu();
  else if (gameOver) drawGameOver();
  else drawGame();
  writeResult();
}

function schedule() {
  clearInterval(interval);
  if (mode === 'playing' && !paused && !gameOver) interval = setInterval(step, computeSpeed(score));
}

function newGame() {
  clearInterval(interval);
  mode = 'playing';
  snake = [[12, 5], [12, 6]];
  direction = 'up';
  score = 0;
  foodsEaten = 0;
  paused = false;
  gameOver = false;
  reason = null;
  placeFood();
  schedule();
  draw();
}

function endGame(message) {
  clearInterval(interval);
  gameOver = true;
  paused = false;
  reason = message;
  draw();
}

function step() {
  if (paused || gameOver || mode !== 'playing') return;
  const [x, y] = snake[0];
  const delta = { up: [0, -1], down: [0, 1], left: [-1, 0], right: [1, 0] }[direction];
  const head = [x + delta[0], y + delta[1]];
  if (head[0] < 0 || head[0] >= WIDTH || head[1] < 0 || head[1] >= HEIGHT) {
    endGame('You hit the wall!');
    return;
  }
  if (snake.some(([sx, sy]) => sx === head[0] && sy === head[1])) {
    endGame('You ate yourself!');
    return;
  }
  snake.unshift(head);
  if (food && head[0] === food.x && head[1] === food.y) {
    score++;
    highScore = Math.max(highScore, score);
    foodsEaten++;
    placeFood();
    schedule();
  } else {
    snake.pop();
  }
  draw();
}

function turn(next) {
  const opposite = { up: 'down', down: 'up', left: 'right', right: 'left' };
  if (opposite[direction] !== next) direction = next;
}

readline.emitKeypressEvents(process.stdin);
process.stdin.setRawMode(true);
process.stdin.on('keypress', (text, key) => {
  if (key.name === 'q' || (key.ctrl && key.name === 'z')) process.exit(0);
  if (mode === 'menu') {
    if (key.name === 's') newGame();
    return;
  }
  if (gameOver) {
    if (key.name === 'r') newGame();
    else if (key.name === 'm') {
      mode = 'menu';
      gameOver = false;
      draw();
    }
    return;
  }
  if (key.name === 'p') {
    paused = !paused;
    schedule();
  } else if (key.name === 'up') turn('up');
  else if (key.name === 'down') turn('down');
  else if (key.name === 'left') turn('left');
  else if (key.name === 'right') turn('right');
  draw();
});

draw();
