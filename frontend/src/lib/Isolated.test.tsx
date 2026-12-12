import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { formatMoney } from "./format";
import { Isolated } from "./Isolated";

describe("Isolated", () => {
  it("wraps a value in <bdi> so it keeps its own direction", () => {
    render(
      <p dir="rtl">
        הלוואה <Isolated>{formatMoney("-42700", "ILS", "he")}</Isolated> (
        <Isolated>Interactive Brokers</Isolated>)
      </p>,
    );
    expect(screen.getByText("Interactive Brokers").tagName).toBe("BDI");
    expect(screen.getByText(/42,700/).tagName).toBe("BDI");
  });
});
