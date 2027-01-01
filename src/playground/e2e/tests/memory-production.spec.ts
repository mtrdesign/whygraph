import { expect, test } from "@playwright/test";
import { env } from "../env";
import { base, createOrg, githubSignIn, importRepo, orgUrl, signedIn } from "../lib/production";
import { configureStubLlm } from "../lib/usage";

// Chat's memory (plan 87) with two people, on its own organization: a member's
// suggestion and preferences stay theirs, and a project-wide note they save waits
// for someone else to confirm it.
test("a member's suggestion is theirs alone, and a wide note they save waits for a second person", async ({
  browser,
}) => {
  test.setTimeout(300_000);
  const org = orgUrl("recall");
  const fact = "The demo service keeps no state";
  const as = async (login: string) => {
    const context = await browser.newContext({ baseURL: env.prodUrl });
    const page = await context.newPage();
    await githubSignIn(page, login);
    await signedIn(page);
    return { context, page };
  };

  const { context: benContext, page: ben } = await as("ben");
  await ben.goto(`${base.origin}/orgs/new`);
  await createOrg(ben, "Recall", "recall");
  await importRepo(ben, "recall", "ben/demo");
  await configureStubLlm(ben.request, org);
  await ben.goto(`${org}/members`);
  await ben.getByLabel("GitHub username").fill("cy");
  await ben.getByLabel("Access to demo").selectOption("contributor");
  await ben.getByRole("button", { name: "Invite", exact: true }).click();
  await expect(ben.getByText("@cy").first()).toBeVisible();

  // cy asks Chat to remember a fact about the whole project.
  const { context: cyContext, page: cy } = await as("cy");
  const drafts: string[] = [];
  cy.on("response", (res) => {
    const uid = /\/chat\/drafts\/([\w-]+)$/.exec(new URL(res.url()).pathname);
    if (uid) drafts.push(uid[1]);
  });
  await cy.goto(`${org}/p/demo/chat`);
  await cy.getByPlaceholder("Ask about this repository…").fill(`Remember this. [[note: ${fact}]]`);
  await cy.getByRole("button", { name: "Send", exact: true }).click();
  const draft = cy.getByTestId("draft-card");
  await expect(draft).toContainText(fact);

  // The owner of the organization can neither open it nor see it among the notes.
  const api = `${org}/api/projects/demo`;
  const read = (path: string) => ben.request.get(`${api}${path}`, { headers: { "X-WhyGraph-Client": "1" } });
  const notes = async () => {
    const res = await read("/notes");
    expect(res.status()).toBe(200);
    return res.text();
  };
  expect(drafts.length).toBeGreaterThan(0);
  expect((await read(`/chat/drafts/${drafts[0]}`)).status()).toBe(404);
  expect(await notes()).not.toContain(fact);

  // Saved, it is a proposal the member cannot confirm alone.
  await draft.getByRole("button", { name: "Save for the team" }).click();
  const note = cy.getByTestId("note-card");
  await expect(note).toContainText("Waiting for review");
  await expect(cy.getByTestId("note-card-second")).toBeVisible();
  await expect(note.getByRole("button", { name: "Confirm" })).toHaveCount(0);
  await expect(note.getByRole("link", { name: "Review" })).toBeVisible();
  await cy.screenshot({ path: test.info().outputPath("second-person.png") });

  // The owner finds it on the Notes page and confirms it; cy's card follows.
  await ben.goto(`${org}/p/demo/notes`);
  const review = ben.getByRole("article", { name: "Note 1" });
  await expect(review).toContainText(fact);
  // The first Confirm opens the text for a last look, the second one confirms it.
  await review.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect(review.getByLabel("Note text")).toHaveValue(fact);
  await review.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect.poll(notes).toContain('"status":"confirmed"');
  await cy.reload();
  await expect(note).toContainText("Confirmed");

  // Preferences are per person.
  await cy.getByRole("button", { name: "Preferences" }).click();
  await cy.getByLabel("New preference").fill("Keep answers short");
  await cy.getByRole("button", { name: "Add", exact: true }).click();
  await expect(cy.getByRole("dialog")).toContainText("1 of 20");
  await ben.goto(`${org}/p/demo/chat`);
  await ben.getByRole("button", { name: "Preferences" }).click();
  await expect(ben.getByRole("dialog")).toContainText("No preferences yet");

  await cyContext.close();
  await benContext.close();
});
