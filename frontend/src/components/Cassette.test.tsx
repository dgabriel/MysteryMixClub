import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { Cassette } from "./Cassette";

// The full-colour cassette (MysteryMixClub-ucsmr6.13).

function ruledLines(container: HTMLElement) {
  return container.querySelector('[data-part="ruled-lines"]');
}

describe("Cassette", () => {
  it("shows the ruled lines and no title by default", () => {
    const { container } = render(<Cassette />);
    expect(ruledLines(container)).not.toBeNull();
    expect(screen.queryByTestId("cassette-title")).not.toBeInTheDocument();
  });

  it("hides the lines with showLines={false}", () => {
    const { container } = render(<Cassette showLines={false} />);
    expect(ruledLines(container)).toBeNull();
  });

  it("writes the title as typed, hidden from screen readers, with the lines gone", () => {
    const { container } = render(<Cassette title="Songs for a Rainy Day" />);
    const title = screen.getByTestId("cassette-title");
    expect(title).toHaveTextContent("Songs for a Rainy Day");
    expect(title.closest('[aria-hidden="true"]')).not.toBeNull();
    expect(ruledLines(container)).toBeNull();
    // Nothing on the cassette is announced: the page's own heading says it.
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
});
