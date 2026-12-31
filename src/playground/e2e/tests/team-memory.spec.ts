import { expect, test, type Page } from "@playwright/test";
import { env } from "../env";
import { themeRepos } from "../lib/fixtures";
import { horizontalOverflow } from "../lib/overflow";
import { themeOf } from "../lib/ui";
import { configureStubLlm, STUB_REPLY } from "../lib/usage";

// Chat's memory (plan 87) in local mode, against the fake LLM, which drafts what a
// `[[note: ...]]` / `[[preference: ...]]` marker asks for and says in its reply which
// team note and which preferences reached it. On the theme's second project, after
// sidebar-chats.spec.ts, so the usage spec's ledger stays untouched.
const DESKTOP = { width: 1280, height: 900 };
const PHONE = { width: 390, height: 844 };

async function ask(page: Page, text: string): Promise<void> {
  await page.getByPlaceholder("Ask about this repository…").fill(text);
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByRole("button", { name: "Bad answer" }).last()).toBeVisible();
}

/** Look at the open page at a phone's width too, and keep both pictures. */
async function shoot(page: Page, name: string): Promise<void> {
  const file = (size: string) => test.info().outputPath(`${name}-${size}.png`);
  await page.screenshot({ path: file("desktop") });
  await page.setViewportSize(PHONE);
  await page.waitForTimeout(300);
  expect(await horizontalOverflow(page), name).toEqual([]);
  await page.screenshot({ path: file("phone") });
  await page.setViewportSize(DESKTOP);
}

test("a suggestion is private until saved, then answers use it; a correction and a preference", async ({
  page,
}, testInfo) => {
  test.setTimeout(120_000);
  const { billing } = themeRepos(themeOf(testInfo));
  const project = `/p/${billing.slug}`;
  const fact = "The billing importer retries twice";
  await page.goto("/");
  await configureStubLlm(page.request, env.baseUrl);
  await page.goto(`${project}/chat`);

  // A suggested note is a private card: the Notes page does not have it.
  await ask(page, `Remember this for the team. [[note: ${fact}]]`);
  const draft = page.getByTestId("draft-card");
  await expect(draft).toContainText(fact);
  await expect(draft).toContainText("Only you can see this.");
  await expect(draft).toContainText("Not checked against the code");
  await shoot(page, "draft");
  const chat = page.url();
  await page.goto(`${project}/notes`);
  await expect(page.locator("h1").first()).toBeVisible();
  await expect(page.getByText("Nothing is waiting for review.")).toBeVisible();
  await expect(page.locator("main").getByText(fact)).toHaveCount(0);

  // It is still open after a reload; one click saves and confirms it.
  await page.goto(chat);
  await draft.getByRole("button", { name: "Save for the team" }).click();
  const note = page.getByTestId("note-card");
  await expect(note).toContainText("Confirmed");
  await expect(note).toContainText(fact);
  await expect(draft).toHaveCount(0);
  await shoot(page, "saved");
  const id = /Note #(\d+)/.exec((await note.textContent()) ?? "")![1];

  // The next question that shares words with it carries its id to the model.
  await ask(page, "How often does the billing importer retry?");
  await expect(page.getByText(`${STUB_REPLY} Per note #${id}.`)).toBeVisible();

  // A thumbs down sends the correction as a message; its suggestion can be dropped.
  await page.getByRole("button", { name: "Bad answer" }).last().click();
  const panel = page.getByTestId("rating-popover");
  await panel.getByRole("button", { name: "Wrong", exact: true }).click();
  await panel.getByLabel("What is correct?").fill("Three times. [[note: The billing importer retries three times]]");
  await shoot(page, "correction");
  await panel.getByRole("button", { name: "Send as correction" }).click();
  await expect(page.getByText("Correction to your last answer: Three times.")).toBeVisible();
  await expect(draft).toContainText("retries three times");
  await draft.getByRole("button", { name: "Not now" }).click();
  await expect(page.getByTestId("draft-card-dismissed")).toBeVisible();

  // A preference: suggested, remembered, sent with the next question, switched off.
  await ask(page, "[[preference: Answer in Bulgarian]]");
  await draft.getByRole("button", { name: "Remember for me" }).click();
  await expect(page.getByTestId("draft-card-remembered")).toBeVisible();
  await ask(page, "What is this repository?");
  await expect(page.getByText("Preferences: Answer in Bulgarian")).toHaveCount(1);
  await page.getByRole("button", { name: "Preferences" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("1 of 20");
  await shoot(page, "preferences");
  const use = dialog.getByRole("switch");
  await use.click();
  await expect(use).not.toBeChecked();
  await page.keyboard.press("Escape");
  await ask(page, "And who works on it?");
  await expect(page.getByText(STUB_REPLY).last()).toBeVisible();
  await expect(page.getByText("Preferences: Answer in Bulgarian")).toHaveCount(1);
});
