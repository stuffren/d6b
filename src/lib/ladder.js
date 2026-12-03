export function tierRank(tier) {
  return tier === '8+' ? 9 : Number(tier);
}

export function monthsOf(dates) {
  return [...new Set(dates.map((d) => d.slice(0, 7)))];
}

export async function loadLadderByMonth(fetcher, dates) {
  const months = monthsOf(dates);
  const ladders = await Promise.all(months.map((m) => fetcher(m).catch(() => null)));
  const ladderByMonth = {};
  for (const ml of ladders) {
    if (ml && ml.month) ladderByMonth[ml.month] = ml;
  }
  return ladderByMonth;
}

export async function loadLadder(fetcher, dates) {
  const ladderByMonth = await loadLadderByMonth(fetcher, dates);
  return mergeLadder(ladderByMonth, dates);
}

export function mergeLadder(ladderByMonth, windowDates) {
  const allTiers = [...new Set(Object.values(ladderByMonth).flatMap((ml) => ml.tiers || []))]
    .sort((a, b) => tierRank(a) - tierRank(b));

  const mergedCells = {};
  for (const d of windowDates) {
    const month = d.slice(0, 7);
    const ml = ladderByMonth[month];
    if (!ml) continue;
    mergedCells[d] = ml.cells?.[d] || {};
  }

  return { tiers: allTiers, dates: [...windowDates], cells: mergedCells };
}