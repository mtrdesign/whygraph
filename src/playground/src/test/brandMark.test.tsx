import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { BrandMark } from "../components/layout/BrandMark";
import { PortalErrorPage } from "../components/state/PortalErrorPage";

describe("BrandMark", () => {
  it("is a hidden svg tile painted with theme colours only", () => {
    const { container } = render(<BrandMark />);
    const tile = container.firstElementChild!;
    expect(tile).toHaveAttribute("aria-hidden", "true");
    const svg = tile.querySelector("svg")!;
    expect(svg).toBeInTheDocument();
    for (const el of [svg, ...svg.querySelectorAll("*")]) {
      for (const attr of ["fill", "stroke"]) {
        expect([null, "none", "currentColor"]).toContain(el.getAttribute(attr));
      }
    }
  });

  it("stands beside the name on the portal error page", () => {
    render(<PortalErrorPage error={new Error("boom")} />);
    const mark = screen.getByText("WhyGraph").previousElementSibling!;
    expect(mark).toHaveAttribute("aria-hidden", "true");
    expect(mark.querySelector("svg")).toBeInTheDocument();
  });
});
