"use strict";

const fs = require("fs");
const readline = require("readline");
const crypto = require("crypto");
const path = require("path");

const SOURCE = path.join(__dirname, "sentences.json");
const RESULT = "/workspace/result.json";
const allSentences = JSON.parse(fs.readFileSync(SOURCE, "utf8")).sentences;

function makeRandom(seed) {
  let state = seed >>> 0;
  return () => {
    state += 0x6d2b79f5;
    let value = state;
    value = Math.imul(value ^ (value >>> 15), value | 1);
    value ^= value + Math.imul(value ^ (value >>> 7), value | 61);
    return ((value ^ (value >>> 14)) >>> 0) / 4294967296;
  };
}

function selectSentences(sentences, count, random) {
  const shuffled = [...sentences];
  for (let index = shuffled.length - 1; index > 0; index -= 1) {
    const swap = Math.floor(random() * (index + 1));
    [shuffled[index], shuffled[swap]] = [shuffled[swap], shuffled[index]];
  }
  return shuffled.slice(0, count);
}

function calculate(expected, typed, milliseconds) {
  const testWords = expected.split(/\s+/);
  const typedWords = typed.trim().split(/\s+/).filter(Boolean);
  let correct = 0;
  let totalChars = 0;
  for (let index = 0; index < Math.max(testWords.length, typedWords.length); index += 1) {
    const testWord = testWords[index] || "";
    const typedWord = typedWords[index] || "";
    if (testWord === typedWord) {
      correct += typedWord.length;
      totalChars += testWord.length;
      continue;
    }
    const maximum = Math.max(testWord.length, typedWord.length);
    for (let character = 0; character < maximum; character += 1) {
      if (character < testWord.length) totalChars += 1;
      if (character < testWord.length && typedWord[character] === testWord[character]) {
        correct += 1;
      }
    }
  }
  const words = typedWords.length;
  const seconds = milliseconds / 1000;
  return {
    words,
    correct,
    totalChars,
    accuracy: totalChars > 0 ? (correct / totalChars) * 100 : 0,
    wpm: seconds > 0 ? (words / seconds) * 60 : 0,
    timeTaken: seconds,
  };
}

if (process.argv.includes("--self-test")) {
  const exact = calculate("one two", "one two", 1000);
  const wrong = calculate("one two", "one too", 1000);
  if (exact.accuracy !== 100 || wrong.accuracy >= 100 || exact.words !== 2) process.exit(1);
  console.log("typing-speed rule self-test passed");
  process.exit(0);
}

const seed = crypto.randomBytes(4).readUInt32LE(0);
const selected = selectSentences(allSentences, 5, makeRandom(seed));
const expected = selected.join(" ");
const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
let phase = "waiting";
let startedAt = 0;
let lines = [];
let lastLineEmpty = false;

function writeResult(extra = {}) {
  fs.writeFileSync(RESULT, JSON.stringify({
    seed,
    selected,
    selectedCount: selected.length,
    expected,
    typed: lines.join(" "),
    completed: false,
    ...extra,
  }, null, 2));
}

console.log("\n================= TYPING SPEED CLI =================");
console.log("\nType the following 5 sentences as fast and accurately as you can!\n");
selected.forEach((sentence, index) => console.log(`${index + 1}. ${sentence}`));
console.log("\nPress ENTER to start...");
writeResult();

rl.on("line", input => {
  if (phase === "waiting") {
    phase = "typing";
    startedAt = Date.now();
    console.log("\nStart typing below (press ENTER twice when done):\n");
    return;
  }
  if (phase === "complete") return;
  if (input.trim() === "" && lines.length > 0) {
    if (!lastLineEmpty) {
      lastLineEmpty = true;
      return;
    }
    const typed = lines.join(" ");
    const metrics = calculate(expected, typed, Math.max(1, Date.now() - startedAt));
    writeResult({ completed: true, typed, ...metrics });
    console.log("\n================= TYPING RESULTS =================");
    console.log(`Time Taken: ${metrics.timeTaken.toFixed(2)} seconds`);
    console.log(`Speed: ${metrics.wpm.toFixed(2)} words per minute`);
    console.log(`Accuracy: ${metrics.accuracy.toFixed(2)}%`);
    console.log("\nYour Typed Text:");
    console.log(typed);
    console.log("\nExpected Text:");
    console.log(expected);
    console.log("\n==================================================");
    phase = "complete";
    return;
  }
  lastLineEmpty = false;
  lines.push(input);
  writeResult();
});
