#!/usr/bin/env node
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');

const date = process.argv[2];
if (!/^\d{4}-\d{2}-\d{2}$/.test(date ?? '')) {
  console.error('用法: node scripts/screen.js YYYY-MM-DD');
  process.exit(1);
}

async function readJson(file, hint) {
  try {
    return JSON.parse(await readFile(file, 'utf8'));
  } catch {
    console.error(`读取失败: ${file}`);
    console.error(hint);
    process.exit(1);
  }
}

const pool = await readJson(
  path.join(ROOT, 'gather', 'data', 'limit_up', `${date}.json`),
  '该交易日没有涨停池数据，请确认日期或先运行采集'
);
const mainline = await readJson(
  path.join(ROOT, 'dist', 'data', 'mainline', `${date.slice(0, 7)}.json`),
  '主线产物缺失，请先运行 npm run build:data'
);
const day = mainline.days.find((d) => d.date === date);
if (!day) {
  console.error(`读取失败: ${date} 不在主线产物中`);
  console.error('请先运行 npm run build:data 生成每日主线');
  process.exit(1);
}

const directions = day.topics.slice(0, 2).map((t) => t.name);
const sealRatio = (s) =>
  s.float_market_cap && s.seal_amount !== 1 ? s.seal_amount / s.float_market_cap : null;

const core = [];
const skipped = { late: 0, highBoard: 0, firstBoard: 0, offMain: 0 };
for (const s of pool.stocks) {
  if (s.is_delisting) continue;
  if (!directions.includes(s.theme)) skipped.offMain += 1;
  else if (s.seal_time > '10:00:00') skipped.late += 1;
  else if (s.board_count >= 5) skipped.highBoard += 1;
  else if (s.board_count === 1) skipped.firstBoard += 1;
  else core.push(s);
}

core.sort((a, b) => {
  const ra = sealRatio(a) ?? -1;
  const rb = sealRatio(b) ?? -1;
  if (rb !== ra) return rb - ra;
  return a.code < b.code ? -1 : a.code > b.code ? 1 : 0;
});

const shown = core.slice(0, 3);
const format = (s) => {
  const ratio = sealRatio(s);
  const auction = s.seal_time <= '09:25:59' ? ' [竞价一字·开盘不可买]' : '';
  const pct = ratio === null ? '封流比无数据' : `封流比${(ratio * 100).toFixed(2)}%`;
  return `${s.name} ${s.board_count}板 ${s.seal_time} ${pct}${auction}`;
};

console.log(`${date} 主线方向: ${directions.join(' / ')}`);
if (shown.length) shown.forEach((s, i) => console.log(`${i + 1}. ${format(s)}`));
else console.log('今日无符合条件标的');
console.log(
  `排除: 尾盘${skipped.late} 高位${skipped.highBoard} 首板${skipped.firstBoard} 非主线${skipped.offMain} | 同档截断${core.length - shown.length}`
);