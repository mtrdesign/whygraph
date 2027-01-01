import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MessageBubble, type AssistantTurn, type UserTurn } from "../components/chat/MessageBubble";

afterEach(cleanup);

function assistant(overrides: Partial<AssistantTurn> = {}): AssistantTurn {
  return { kind: "assistant", segments: [""], activityGroups: [[]], ...overrides };
}

function user(overrides: Partial<UserTurn> = {}): UserTurn {
  return { kind: "user", content: "why is this here?", id: 1, ...overrides };
}

const card = { id: "c1", name: "search_symbols", arguments: { query: "x" }, result: "{}", running: false };

describe("MessageBubble: how a turn without text ends", () => {
  it("shows the no-reply line, not Thinking…, for settled tool cards with no text", () => {
    render(<MessageBubble turn={assistant({ activityGroups: [[card]], thinking: false })} />);
    expect(screen.getByTestId("no-reply")).toHaveTextContent("The model ended its turn without a reply.");
    expect(screen.queryByText("Thinking…")).toBeNull();
  });

  it("shows the no-reply line for a settled turn with nothing at all", () => {
    render(<MessageBubble turn={assistant()} />);
    expect(screen.getByTestId("no-reply")).toBeInTheDocument();
    expect(screen.queryByText("Thinking…")).toBeNull();
  });

  it("shows Thinking… only while the turn is live", () => {
    render(<MessageBubble turn={assistant({ thinking: true })} />);
    expect(screen.getByText("Thinking…")).toBeInTheDocument();
    expect(screen.queryByTestId("no-reply")).toBeNull();
  });

  it("shows neither while a tool is running", () => {
    render(<MessageBubble turn={assistant({ activityGroups: [[{ ...card, result: undefined, running: true }]] })} />);
    expect(screen.queryByText("Thinking…")).toBeNull();
    expect(screen.queryByTestId("no-reply")).toBeNull();
  });

  it("an error is its own ending, not a missing reply", () => {
    render(<MessageBubble turn={assistant({ error: "Stopped." })} />);
    expect(screen.queryByTestId("no-reply")).toBeNull();
  });

  it("a turn with text has a reply", () => {
    render(<MessageBubble turn={assistant({ segments: ["Because history."] })} />);
    expect(screen.queryByTestId("no-reply")).toBeNull();
  });
});

describe("MessageBubble: Regenerate on a reply that said nothing", () => {
  it("offers Regenerate on the no-reply line when the thread allows it", () => {
    const onRegenerate = vi.fn();
    render(<MessageBubble turn={assistant({ id: 2 })} onRegenerate={onRegenerate} />);
    fireEvent.click(screen.getByRole("button", { name: "Regenerate" }));
    expect(onRegenerate).toHaveBeenCalledTimes(1);
  });

  it("offers nothing on an older turn (no handler) or while a turn streams", () => {
    const { rerender } = render(<MessageBubble turn={assistant({ id: 2 })} />);
    expect(screen.queryByRole("button", { name: "Regenerate" })).toBeNull();
    rerender(<MessageBubble turn={assistant({ id: 2 })} onRegenerate={() => {}} busy />);
    expect(screen.queryByRole("button", { name: "Regenerate" })).toBeNull();
  });
});

describe("MessageBubble: how a turn was cut short", () => {
  it("says so when the reply hit the output limit (either spelling)", () => {
    for (const finishReason of ["max_tokens", "length"]) {
      const { unmount } = render(<MessageBubble turn={assistant({ segments: ["Half an ans"], finishReason })} />);
      expect(screen.getByTestId("output-limit-notice")).toHaveTextContent("The reply hit the output limit.");
      expect(screen.queryByTestId("declined-notice")).toBeNull();
      unmount();
    }
  });

  it("offers Continue in the notice only with a handler and while nothing streams", () => {
    const onContinue = vi.fn();
    const turn = assistant({ segments: ["Half an ans"], finishReason: "max_tokens", id: 2 });
    const { rerender } = render(<MessageBubble turn={turn} />);
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    rerender(<MessageBubble turn={turn} onContinue={onContinue} busy />);
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    rerender(<MessageBubble turn={turn} onContinue={onContinue} />);
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onContinue).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("output-limit-notice")).toContainElement(screen.getByRole("button", { name: "Continue" }));
  });

  it("says so when the provider declined (either spelling)", () => {
    for (const finishReason of ["refusal", "content_filter"]) {
      const { unmount } = render(<MessageBubble turn={assistant({ segments: ["I can't"], finishReason })} />);
      expect(screen.getByTestId("declined-notice")).toHaveTextContent("The provider declined to answer.");
      expect(screen.queryByTestId("output-limit-notice")).toBeNull();
      unmount();
    }
  });

  it("says nothing for a normal ending", () => {
    render(<MessageBubble turn={assistant({ segments: ["Done."], finishReason: "stop" })} />);
    expect(screen.queryByTestId("output-limit-notice")).toBeNull();
    expect(screen.queryByTestId("declined-notice")).toBeNull();
    expect(screen.queryByTestId("trimmed-notice")).toBeNull();
  });

  it("says when older tool results were shortened", () => {
    render(<MessageBubble turn={assistant({ segments: ["Done."], trimmed: true })} />);
    expect(screen.getByTestId("trimmed-notice")).toHaveTextContent(
      "Older tool results in this turn were shortened to fit the context.",
    );
  });

  it("shows a status note in place of Thinking…", () => {
    render(<MessageBubble turn={assistant({ thinking: true, statusNote: "Stopping the previous reply…" })} />);
    expect(screen.getByText("Stopping the previous reply…")).toBeInTheDocument();
    expect(screen.queryByText("Thinking…")).toBeNull();
  });
});

describe("MessageBubble: Copy", () => {
  const stubClipboard = () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    return writeText;
  };

  it("copies the reply's text segments, not its tool cards or notices", async () => {
    const writeText = stubClipboard();
    render(
      <MessageBubble
        turn={assistant({
          segments: ["First part.", "Second part."],
          activityGroups: [[card], []],
          finishReason: "max_tokens",
        })}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Copy reply" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("First part.\n\nSecond part."));
  });

  it("copies a question as written", async () => {
    const writeText = stubClipboard();
    render(<MessageBubble turn={user()} />);
    fireEvent.click(screen.getByRole("button", { name: "Copy message" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("why is this here?"));
  });

  it("has nothing to copy on a reply with no text", () => {
    render(<MessageBubble turn={assistant({ activityGroups: [[card]] })} />);
    expect(screen.queryByRole("button", { name: "Copy reply" })).toBeNull();
  });
});

describe("MessageBubble: actions", () => {
  const versions = { index: 2, count: 3, siblings: [5, 9, 14] };

  it("shows Regenerate where the thread passes it, and not where it does not", () => {
    const { unmount } = render(
      <MessageBubble turn={assistant({ segments: ["Latest."], id: 20 })} onRegenerate={() => {}} />,
    );
    expect(screen.getByRole("button", { name: "Regenerate reply" })).toBeInTheDocument();
    unmount();

    // A turn the thread gives no handler (a live turn, or one whose question is not persisted): no button.
    render(<MessageBubble turn={assistant({ segments: ["Older."], id: 10 })} />);
    expect(screen.queryByRole("button", { name: "Regenerate reply" })).toBeNull();
    expect(screen.getByRole("button", { name: "Copy reply" })).toBeInTheDocument();
  });

  it("hides every action and arrow while a turn streams", () => {
    render(
      <>
        <MessageBubble
          turn={user({ versions })}
          busy
          onEdit={() => {}}
          onFork={() => {}}
          onBranch={() => {}}
        />
        <MessageBubble
          turn={assistant({ segments: ["Hi."], versions })}
          busy
          onRegenerate={() => {}}
          onFork={() => {}}
          onBranch={() => {}}
        />
      </>,
    );
    for (const name of [
      "Copy message",
      "Edit message",
      "Copy reply",
      "Regenerate reply",
      "Branch from here",
      "Previous version",
      "Next version",
    ]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
    expect(screen.queryByTestId("version-arrows")).toBeNull();
  });

  it("shows Branch from here on a question and on a reply where the thread passes it", () => {
    const onFork = vi.fn();
    const { unmount } = render(<MessageBubble turn={user()} onFork={onFork} />);
    fireEvent.click(screen.getByRole("button", { name: "Branch from here" }));
    expect(onFork).toHaveBeenCalledTimes(1);
    unmount();

    // A reply with nothing to copy or regenerate still offers it.
    const reply = render(<MessageBubble turn={assistant({ segments: ["Hi."], id: 2, lastId: 4 })} onFork={onFork} />);
    fireEvent.click(screen.getByRole("button", { name: "Branch from here" }));
    expect(onFork).toHaveBeenCalledTimes(2);
    reply.unmount();

    render(<MessageBubble turn={user()} />);
    expect(screen.queryByRole("button", { name: "Branch from here" })).toBeNull();
  });

  it("shows no actions on a live turn that is still thinking", () => {
    render(<MessageBubble turn={assistant({ segments: ["Par"], thinking: true })} onRegenerate={() => {}} />);
    expect(screen.queryByRole("button", { name: "Copy reply" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Regenerate reply" })).toBeNull();
  });

  it("edits a question: Enter saves, Shift+Enter is a newline, Escape cancels, unchanged is a cancel", () => {
    const onEdit = vi.fn();
    render(<MessageBubble turn={user()} onEdit={onEdit} />);

    fireEvent.click(screen.getByRole("button", { name: "Edit message" }));
    let box = screen.getByRole("textbox", { name: "Edit message" });
    expect(box).toHaveValue("why is this here?");
    fireEvent.keyDown(box, { key: "Escape" });
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(onEdit).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Edit message" }));
    box = screen.getByRole("textbox", { name: "Edit message" });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onEdit).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Edit message" }));
    box = screen.getByRole("textbox", { name: "Edit message" });
    fireEvent.change(box, { target: { value: "why is this *here*?" } });
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(onEdit).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox")).toBeInTheDocument();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onEdit).toHaveBeenCalledWith("why is this *here*?");
    expect(screen.queryByRole("textbox")).toBeNull();
  });
});

describe("MessageBubble: version arrows", () => {
  it("show only when a message has more than one version", () => {
    const { rerender } = render(<MessageBubble turn={user()} onBranch={() => {}} />);
    expect(screen.queryByTestId("version-arrows")).toBeNull();

    rerender(
      <MessageBubble turn={user({ versions: { index: 1, count: 1, siblings: [1] } })} onBranch={() => {}} />,
    );
    expect(screen.queryByTestId("version-arrows")).toBeNull();

    rerender(
      <MessageBubble
        turn={user({ versions: { index: 2, count: 3, siblings: [1, 4, 8] } })}
        onBranch={() => {}}
      />,
    );
    expect(screen.getByTestId("version-arrows")).toHaveTextContent("2/3");
  });

  it("step to the neighbouring sibling, and stop at the ends", () => {
    const onBranch = vi.fn();
    const { rerender } = render(
      <MessageBubble
        turn={assistant({ segments: ["B"], versions: { index: 2, count: 3, siblings: [10, 20, 30] } })}
        onBranch={onBranch}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Previous version" }));
    expect(onBranch).toHaveBeenLastCalledWith(10);
    fireEvent.click(screen.getByRole("button", { name: "Next version" }));
    expect(onBranch).toHaveBeenLastCalledWith(30);

    rerender(
      <MessageBubble
        turn={assistant({ segments: ["A"], versions: { index: 1, count: 3, siblings: [10, 20, 30] } })}
        onBranch={onBranch}
      />,
    );
    expect(screen.getByRole("button", { name: "Previous version" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Next version" })).toBeEnabled();

    rerender(
      <MessageBubble
        turn={assistant({ segments: ["C"], versions: { index: 3, count: 3, siblings: [10, 20, 30] } })}
        onBranch={onBranch}
      />,
    );
    expect(screen.getByRole("button", { name: "Next version" })).toBeDisabled();
  });
});

describe("MessageBubble: reasoning", () => {
  it("renders reasoning collapsed above its round's text, and Copy leaves it out", async () => {
    window.localStorage.removeItem("whygraph.chat.reasoningOpen");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    render(
      <MessageBubble
        turn={{
          kind: "assistant",
          segments: ["The answer."],
          activityGroups: [[]],
          reasoning: ["private chain of thought"],
        }}
      />,
    );
    const block = screen.getByTestId("reasoning") as HTMLDetailsElement;
    expect(block.open).toBe(false);
    expect(block).toHaveTextContent("Reasoning");
    fireEvent.click(screen.getByRole("button", { name: "Copy reply" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("The answer."));
  });

  it("remembers that this viewer opened reasoning", () => {
    window.localStorage.setItem("whygraph.chat.reasoningOpen", "1");
    render(
      <MessageBubble
        turn={{ kind: "assistant", segments: ["a"], activityGroups: [[]], reasoning: ["r"] }}
      />,
    );
    expect((screen.getByTestId("reasoning") as HTMLDetailsElement).open).toBe(true);
    window.localStorage.removeItem("whygraph.chat.reasoningOpen");
  });
});

describe("MessageBubble: rating a reply", () => {
  const rated = (overrides: Partial<AssistantTurn> = {}) =>
    assistant({ id: 2, ratingId: 2, segments: ["Because history."], ...overrides });

  it("shows the thumbs only when the turn has a rating target", () => {
    const { rerender } = render(<MessageBubble turn={rated()} onRate={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Good answer" })).toBeInTheDocument();
    rerender(<MessageBubble turn={rated({ ratingId: undefined })} onRate={vi.fn()} />);
    expect(screen.queryByRole("button", { name: "Good answer" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Bad answer" })).toBeNull();
  });

  it("thumbs up saves a rating and the active thumb clears it", async () => {
    const onRate = vi.fn().mockResolvedValue(undefined);
    render(<MessageBubble turn={rated()} onRate={onRate} />);
    fireEvent.click(screen.getByRole("button", { name: "Good answer" }));
    await waitFor(() => expect(onRate).toHaveBeenLastCalledWith({ rating: 1 }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Good answer" })).toHaveAttribute("aria-pressed", "true"),
    );
    fireEvent.click(screen.getByRole("button", { name: "Good answer" }));
    await waitFor(() => expect(onRate).toHaveBeenLastCalledWith(null));
  });

  it("thumbs down opens the reason popover and sends the reason and comment as text", async () => {
    const onRate = vi.fn().mockResolvedValue(undefined);
    render(<MessageBubble turn={rated()} onRate={onRate} />);
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    expect(screen.getByTestId("rating-popover")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Wrong" }));
    fireEvent.change(screen.getByLabelText("What went wrong (optional)"), { target: { value: "<b>x</b>" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() =>
      expect(onRate).toHaveBeenCalledWith({ rating: -1, reason: "wrong", comment: "<b>x</b>" }),
    );
    expect(screen.queryByTestId("rating-popover")).toBeNull();
  });

  it("an active thumbs-down opens the panel prefilled, with Clear rating", async () => {
    const onRate = vi.fn().mockResolvedValue(undefined);
    render(
      <MessageBubble
        turn={rated({ rating: -1, ratingReason: "wrong", ratingComment: "It is 2 retries." })}
        onRate={onRate}
      />,
    );
    expect(screen.getByRole("button", { name: "Bad answer" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    expect(onRate).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Wrong" })).toHaveAttribute("aria-pressed", "true");
    // Without onCorrect (an older reply) the box and the button stay as before.
    expect(screen.getByLabelText("What went wrong (optional)")).toHaveValue("It is 2 retries.");
    expect(screen.queryByRole("button", { name: "Send as correction" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Clear rating" }));
    await waitFor(() => expect(onRate).toHaveBeenCalledWith(null));
  });

  it.each(["Wrong", "Incomplete", "Not grounded"])("%s asks what is correct and needs text", (label) => {
    const onCorrect = vi.fn().mockResolvedValue(undefined);
    render(<MessageBubble turn={rated()} onRate={vi.fn()} onCorrect={onCorrect} />);
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    fireEvent.click(screen.getByRole("button", { name: label }));
    const box = screen.getByLabelText("What is correct?");
    const button = screen.getByRole("button", { name: "Send as correction" });
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();
    fireEvent.change(box, { target: { value: "   " } });
    expect(button).toBeDisabled();
    fireEvent.change(box, { target: { value: " It is 2. " } });
    fireEvent.click(button);
    const reason = label.toLowerCase().replace(" ", "_");
    expect(onCorrect).toHaveBeenCalledWith({ reason, comment: "It is 2." });
  });

  it("still saves the rating alone when there is nothing to correct with", async () => {
    const onRate = vi.fn().mockResolvedValue(undefined);
    const onCorrect = vi.fn();
    render(<MessageBubble turn={rated()} onRate={onRate} onCorrect={onCorrect} />);
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    fireEvent.click(screen.getByRole("button", { name: "Wrong" }));
    fireEvent.click(screen.getByRole("button", { name: "Rate only" }));
    await waitFor(() => expect(onRate).toHaveBeenCalledWith({ rating: -1, reason: "wrong", comment: undefined }));
    expect(onCorrect).not.toHaveBeenCalled();
  });

  it.each(["Too slow", "Other"])("%s only rates", (label) => {
    render(<MessageBubble turn={rated()} onRate={vi.fn()} onCorrect={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    fireEvent.click(screen.getByRole("button", { name: label }));
    expect(screen.getByRole("button", { name: "Send" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Send as correction" })).toBeNull();
  });

  it("hints at the 500 character limit", () => {
    render(<MessageBubble turn={rated()} onRate={vi.fn()} onCorrect={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Bad answer" }));
    fireEvent.click(screen.getByRole("button", { name: "Wrong" }));
    fireEvent.change(screen.getByLabelText("What is correct?"), { target: { value: "x".repeat(500) } });
    expect(screen.getByTestId("rating-popover")).toHaveTextContent("500 characters is the limit.");
  });
});
