import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

const aiJudgeScss = readFileSync(
  fileURLToPath(new URL("./AiJudgePanel.module.scss", import.meta.url)),
  "utf8",
);

describe("AiJudgePanel 檢查表卡片版操作欄", () => {
  test("卡片版用高權重選擇器清掉操作欄右內距，且表格版不再留永遠不生效的 16px 規則", () => {
    const start = aiJudgeScss.indexOf("@container judge-rubric (max-width: 699px)");
    expect(start).toBeGreaterThanOrEqual(0);
    const cardBlock = aiJudgeScss.slice(start);
    // table-base 的靠右規則權重高於 .rubricTableRow > .rubricActionsCell，
    // 卡片版清零必須用同等權重的選擇器，否則刪除鈕離卡片右緣仍多 24px
    expect(cardBlock).toMatch(
      /\.rubricTable:not\(\[data-layout="cards"\]\) > tbody > tr > \.rubricActionsCell:last-child\s*\{[^}]*padding:\s*0/,
    );
    expect(aiJudgeScss).not.toMatch(/\.rubricTableRow > \.rubricActionsCell\s*\{[^}]*padding-right:\s*\$spacing-16/);
  });

  test("SCSS 可以編譯，編譯後卡片版仍有高權重清零規則", () => {
    const { css } = compile(fileURLToPath(new URL("./AiJudgePanel.module.scss", import.meta.url)));
    expect(css).toMatch(
      /\.rubricTable:not\(\[data-layout="?cards"?\]\) > tbody > tr > \.rubricActionsCell:last-child\s*\{[^}]*padding:\s*0/,
    );
  });

  test("檢查表上方的提案阻擋提示有自己的間距 class，不貼著面板邊緣或表頭", () => {
    const jsx = readFileSync(
      fileURLToPath(new URL("./AiJudgePanel.jsx", import.meta.url)),
      "utf8",
    );
    expect(jsx).toMatch(/proposalBlockerHint[\s\S]*?AiJudgePanel\.blockerProposal/);
    expect(aiJudgeScss).toMatch(
      /\.proposalBlockerHint\s*\{[^}]*margin:\s*0;[^}]*padding:\s*\$spacing-8 \$spacing-16;/,
    );
    const { css } = compile(fileURLToPath(new URL("./AiJudgePanel.module.scss", import.meta.url)));
    expect(css).toMatch(/\.proposalBlockerHint\s*\{[^}]*padding:\s*8px 16px;/);
    // .actionHint 仍供提案卡片內的提示使用，不應被這次改動連帶改到間距
    expect(aiJudgeScss).toMatch(
      /\.actionHint\s*\{[^}]*color:\s*var\(--color-text-muted\);[^}]*font-size:\s*\$font-size-12;/,
    );
  });

  test("未被 AiJudgePanel 使用的類別定義已移除", () => {
    expect(aiJudgeScss).not.toMatch(/^\.field\s*\{/m);
    expect(aiJudgeScss).not.toContain(".fieldInvalid");
    expect(aiJudgeScss).not.toContain(".btnDangerOutline");
    expect(aiJudgeScss).not.toContain(".iconBtnDanger");
    expect(aiJudgeScss).not.toContain(".cardTitle");
    expect(aiJudgeScss).not.toContain(".detectItemWide");
    expect(aiJudgeScss).not.toContain(".detectGrid");
  });
});
