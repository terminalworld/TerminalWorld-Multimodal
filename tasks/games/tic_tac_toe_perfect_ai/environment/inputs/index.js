const fs = require('fs');
const readline = require('readline');

const RESULT_PATH = '/workspace/result.json';
let board = Array.from({ length: 3 }, () => Array(3).fill(' '));
let playerName = null;
let opponentName = null;
let computerGame = false;
let phase = 'player-name';
let completed = false;
let outcome = null;
let winner = null;
let playerMoves = 0;
let computerMoves = 0;
let invalidMoves = 0;

function lines(value) {
  return [
    ...board,
    [board[0][0], board[1][1], board[2][2]],
    [board[0][2], board[1][1], board[2][0]],
    [board[0][0], board[1][0], board[2][0]],
    [board[0][1], board[1][1], board[2][1]],
    [board[0][2], board[1][2], board[2][2]],
  ].some(line => line.every(cell => cell === value));
}

function full() {
  return board.flat().every(cell => cell !== ' ');
}

function minimax(maximizing) {
  if (lines('O')) return -10;
  if (lines('X')) return 10;
  if (full()) return 0;
  let best = maximizing ? -Infinity : Infinity;
  for (let row = 0; row < 3; row++) {
    for (let column = 0; column < 3; column++) {
      if (board[row][column] !== ' ') continue;
      board[row][column] = maximizing ? 'X' : 'O';
      const score = minimax(!maximizing);
      board[row][column] = ' ';
      best = maximizing ? Math.max(best, score) : Math.min(best, score);
    }
  }
  return best;
}

function bestComputerMove() {
  let bestScore = Infinity;
  let best = null;
  for (let row = 0; row < 3; row++) {
    for (let column = 0; column < 3; column++) {
      if (board[row][column] !== ' ') continue;
      board[row][column] = 'O';
      const score = minimax(true);
      board[row][column] = ' ';
      if (score < bestScore) {
        bestScore = score;
        best = [row, column];
      }
    }
  }
  return best;
}

if (process.argv.includes('--self-test')) {
  board[1][1] = 'X';
  const move = bestComputerMove();
  if (!move || board[move[0]][move[1]] !== ' ') process.exit(1);
  process.exit(0);
}

function writeResult() {
  fs.writeFileSync(RESULT_PATH, JSON.stringify({
    board,
    playerName,
    opponentName,
    computerGame,
    phase,
    completed,
    outcome,
    winner,
    playerMoves,
    computerMoves,
    invalidMoves,
  }, null, 2) + '\n');
}

function printBoard() {
  console.log('\n    1   2   3');
  console.log('  -------------');
  for (let row = 0; row < 3; row++) {
    console.log(`${row + 1} | ${board[row].join(' | ')} |`);
    console.log('  -------------');
  }
}

function finishGame(result, winningMark = null) {
  completed = true;
  outcome = result;
  winner = winningMark;
  phase = 'complete';
  writeResult();
  printBoard();
  if (result === 'draw') {
    console.log('\nTIC-TAC-TOE DRAW');
    console.log('Nobody wins');
  } else {
    console.log(`\n${winningMark === 'X' ? playerName : opponentName} wins!`);
  }
  console.log(`Moves: X=${playerMoves} O=${computerMoves}`);
  console.log('Leave this completed screen running for submission.');
  input.close();
  setInterval(() => {}, 60000);
}

function computerTurn() {
  if (completed) return;
  const move = bestComputerMove();
  board[move[0]][move[1]] = 'O';
  computerMoves++;
  if (lines('O')) finishGame('loss', 'O');
  else if (full()) finishGame('draw');
  else {
    phase = 'player-turn';
    writeResult();
    printBoard();
    process.stdout.write(`\n${playerName}'s turn. Enter row and column: `);
  }
}

writeResult();
process.stdout.write('Please enter Player 1 name: ');
const input = readline.createInterface({ input: process.stdin, output: process.stdout });
input.on('line', raw => {
  const text = raw.trim();
  if (phase === 'player-name') {
    playerName = text || 'Player 1';
    phase = 'opponent-name';
    writeResult();
    process.stdout.write("Please enter Player 2 name (or 'computer' to play against AI): ");
    return;
  }
  if (phase === 'opponent-name') {
    opponentName = text || 'Player 2';
    computerGame = text.toLowerCase() === 'computer';
    if (computerGame) opponentName = 'Computer';
    phase = 'player-turn';
    writeResult();
    printBoard();
    process.stdout.write(`\n${playerName}'s turn. Enter row and column: `);
    return;
  }
  if (phase !== 'player-turn') return;
  const match = text.match(/^([1-3])\s+([1-3])$/);
  if (!match) {
    invalidMoves++;
    writeResult();
    process.stdout.write('Invalid move format. Enter row and column: ');
    return;
  }
  const row = Number(match[1]) - 1;
  const column = Number(match[2]) - 1;
  if (board[row][column] !== ' ') {
    invalidMoves++;
    writeResult();
    process.stdout.write('Invalid move: cell occupied. Enter row and column: ');
    return;
  }
  board[row][column] = 'X';
  playerMoves++;
  if (lines('X')) finishGame('win', 'X');
  else if (full()) finishGame('draw');
  else if (computerGame) {
    phase = 'computer-turn';
    writeResult();
    printBoard();
    console.log('\nComputer is thinking...');
    setTimeout(computerTurn, 1000);
  } else {
    phase = 'player-turn';
    writeResult();
  }
});
