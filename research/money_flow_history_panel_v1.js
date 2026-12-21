// Mount inside the existing History tab only. renderFlex is the site's existing
// trusted original-FLEX renderer; readCards must use its authenticated local API.
export async function showStockHistory({container, day, symbol, readCards, renderFlex}) {
  const data = await readCards(day, symbol);
  const grid = document.createElement("div");
  grid.className = "mf-history-pair";
  for (const [key, label] of [["recognition","原始辨識 FLEX"],["topic","AI 題材研究 FLEX"]]) {
    const section = document.createElement("section");
    const title = document.createElement("h3");
    title.textContent = label;
    section.append(title);
    if (!data[key]?.length) {
      const empty = document.createElement("p");
      empty.textContent = "尚無資料";
      section.append(empty);
    } else {
      for (const item of data[key]) {
        const card = document.createElement("div");
        renderFlex(card, item.flex); // no regeneration, no HTML interpolation
        section.append(card);
      }
    }
    grid.append(section);
  }
  container.replaceChildren(grid);
}

// Existing History tab only. The host supplies authenticated readers and its
// existing FLEX renderer. In the original post-close list renderer, call
// onStockSelect(symbol) from the existing stock row click handler.
export async function showHistory({container, readDays, readEvents, readCards, renderFlex}) {
  const days = await readDays();
  const nav = document.createElement("div");
  const body = document.createElement("div");
  const detail = document.createElement("div");
  container.replaceChildren(nav, body, detail);
  let generation = 0;
  async function selectDay(day) {
    const current = ++generation;
    const rows = await readEvents(day);
    if (current !== generation) return;
    body.replaceChildren();
    detail.replaceChildren();
    for (const row of rows) {
      const card = document.createElement("div");
      renderFlex(card, row.flex, {
        // Display metadata is separate from the immutable original FLEX.
        recognition: {
          stockName: row.stock_name ?? null,
          price: row.recognition_price ?? null,
          time: row.recognition_time ?? null,
          missingFields: row.missing_fields ?? []
        },
        onStockSelect: async symbol => {
          if (current !== generation) return;
          await showStockHistory({container:detail, day, symbol, readCards, renderFlex});
        }
      });
      body.append(card);
    }
  }
  for (const day of days) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = day;
    button.addEventListener("click", () => selectDay(day));
    nav.append(button);
  }
  if (days.length) await selectDay(days[0]);
}
