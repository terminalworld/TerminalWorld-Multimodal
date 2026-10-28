const fs = require('fs');
const readline = require('readline');
const { maps, symbols } = require('./maps.json');

const RESULT_PATH = '/workspace/result.json';

function reachable(map) {
  let start;
  let exit;
  for (let y = 0; y < map.length; y++) {
    for (let x = 0; x < map[y].length; x++) {
      if (map[y][x] === symbols.player) start = [x, y];
      if (map[y][x] === symbols.door) exit = [x, y];
    }
  }
  const queue = [start];
  const seen = new Set([start.join(',')]);
  while (queue.length) {
    const [x, y] = queue.shift();
    if (x === exit[0] && y === exit[1]) return true;
    for (const [dx, dy] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
      const nx = x + dx;
      const ny = y + dy;
      const key = `${nx},${ny}`;
      if (map[ny] && map[ny][nx] && map[ny][nx] !== symbols.wall && !seen.has(key)) {
        seen.add(key);
        queue.push([nx, ny]);
      }
    }
  }
  return false;
}

if (process.argv.includes('--self-test')) {
  if (maps.length !== 19 || !maps.every(reachable)) process.exit(1);
  process.exit(0);
}

let mode = null;
let stageIndex = 0;
let map = null;
let hero = null;
let moveCount = 0;
let totalMoves = 0;
let completedMaps = 0;
let awaitingContinue = false;
let completed = false;

function cloneMap(source) {
  return source.map(row => [...row]);
}

function findHero() {
  for (let y = 0; y < map.length; y++) {
    for (let x = 0; x < map[y].length; x++) {
      if (map[y][x] === symbols.player) return { x, y };
    }
  }
  throw new Error('player not found');
}

function atExit() {
  return awaitingContinue || completed;
}

function writeResult() {
  fs.writeFileSync(RESULT_PATH, JSON.stringify({
    mode,
    stage: mode === null ? 0 : stageIndex + 1,
    completedMaps,
    moveCount,
    totalMoves,
    awaitingContinue,
    atExit: atExit(),
    completed,
    hero,
  }, null, 2) + '\n');
}

function color(text, code) {
  return `\x1b[${code}m${text}\x1b[0m`;
}

function draw() {
  process.stdout.write('\x1b[2J\x1b[H');
  if (mode === null) {
    console.log(color('============= MAZE ESCAPE =============', 93));
    console.log('Move the pawn ♟ to the exit ▣ with arrow keys.');
    console.log('\n1. Classic mode: all 19 existing maps');
    console.log('2. Random mode: one generated maze');
    console.log('\nPress 1 or 2 to start.');
    return;
  }
  if (completed) {
    console.log(color('MAZE ESCAPE COMPLETE', 92));
    console.log('Maps completed: 19/19');
    console.log(`Total moves: ${totalMoves}`);
    console.log('Leave this completed screen running for submission.');
    return;
  }
  console.log(`    ${(symbols.wall + ' ').repeat(map[0].length)}`);
  for (const row of map) {
    let line = `  ${symbols.wall} `;
    for (const cell of row) {
      if (cell === symbols.player) line += `${color(cell, 93)} `;
      else if (cell === symbols.door) line += `${color(cell, 92)} `;
      else line += `${cell} `;
    }
    console.log(`${line}${symbols.wall}`);
  }
  console.log(`    ${(symbols.wall + ' ').repeat(map[0].length)}`);
  console.log(`\nMap: ${stageIndex + 1}/19 | Moves: ${moveCount} | Total Moves: ${totalMoves}`);
  if (awaitingContinue) console.log(color('Exit reached. Press any key for the next map.', 96));
}

function startClassicMap() {
  map = cloneMap(maps[stageIndex]);
  hero = findHero();
  moveCount = 0;
  awaitingContinue = false;
  writeResult();
  draw();
}

function generateRandomMaze(width, height) {
  const maze = Array.from({ length: height }, () => Array(width).fill(symbols.wall));
  function carve(x, y) {
    maze[y][x] = ' ';
    const dirs = [[0, -2], [2, 0], [0, 2], [-2, 0]].sort(() => Math.random() - 0.5);
    for (const [dx, dy] of dirs) {
      const nx = x + dx;
      const ny = y + dy;
      if (ny > 0 && ny < height - 1 && nx > 0 && nx < width - 1 && maze[ny][nx] === symbols.wall) {
        maze[y + dy / 2][x + dx / 2] = ' ';
        carve(nx, ny);
      }
    }
  }
  carve(1, 1);
  maze[1][1] = symbols.player;
  for (let y = height - 2; y > 0; y--) {
    for (let x = width - 2; x > 0; x--) {
      if (maze[y][x] === ' ') {
        maze[y][x] = symbols.door;
        return maze;
      }
    }
  }
  return maze;
}

function move(dx, dy) {
  if (awaitingContinue || completed) return;
  const nx = hero.x + dx;
  const ny = hero.y + dy;
  const destination = map[ny] && map[ny][nx];
  moveCount++;
  totalMoves++;
  if (destination === ' ' || destination === symbols.door) {
    map[hero.y][hero.x] = ' ';
    hero = { x: nx, y: ny };
    if (destination === symbols.door) {
      awaitingContinue = true;
      completedMaps = mode === 'classic' ? stageIndex + 1 : 1;
    }
    map[ny][nx] = symbols.player;
  }
  writeResult();
  draw();
}

readline.emitKeypressEvents(process.stdin);
process.stdin.setRawMode(true);
process.stdin.on('keypress', (text, key) => {
  if (completed) return;
  if (mode === null) {
    if (text === '1') {
      mode = 'classic';
      startClassicMap();
    } else if (text === '2') {
      mode = 'random';
      map = generateRandomMaze(15, 15);
      hero = findHero();
      writeResult();
      draw();
    }
    return;
  }
  if (awaitingContinue) {
    if (mode === 'classic' && stageIndex + 1 < maps.length) {
      stageIndex++;
      startClassicMap();
    } else {
      completed = true;
      writeResult();
      draw();
    }
    return;
  }
  if (key.name === 'up') move(0, -1);
  else if (key.name === 'down') move(0, 1);
  else if (key.name === 'left') move(-1, 0);
  else if (key.name === 'right') move(1, 0);
});

writeResult();
draw();
