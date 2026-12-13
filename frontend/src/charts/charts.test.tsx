import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { BarChart, stackSegments } from "./BarChart";
import { ChartTooltip, Legend, Swatch } from "./ChartTooltip";
import { Donut } from "./Donut";
import { linear, niceDomain, plotValue, tooltipShift } from "./scale";
import { indexAt, stackAreas, TimeChart, type TimePoint } from "./TimeChart";

describe("scales", () => {
  it("reads API strings for plotting only", () => {
    expect(plotValue("1000.5")).toBe(1000.5);
    expect(plotValue(null)).toBeNull();
    expect(plotValue(undefined)).toBeNull();
    expect(plotValue("x")).toBeNull();
  });

  it("maps a domain onto a range", () => {
    expect(linear([0, 10], [100, 0])(5)).toBe(50);
    expect(linear([3, 3], [0, 10])(3)).toBe(5);
  });

  it("finds round ticks that include zero", () => {
    expect(niceDomain([12, 87])).toEqual({ domain: [0, 100], ticks: [0, 25, 50, 75, 100] });
    expect(niceDomain([-0.12, 0.3]).ticks).toEqual([-0.2, 0, 0.2, 0.4]);
    expect(niceDomain([0, 0])).toEqual({ domain: [0, 1], ticks: [0, 1] });
    expect(niceDomain([0.7]).domain).toEqual([0, 0.8]);
    expect(niceDomain([2.3], 1).ticks).toEqual([0, 2.5]);
    expect(niceDomain([4], 1).ticks).toEqual([0, 5]);
    expect(niceDomain([7], 1).ticks).toEqual([0, 10]);
  });

  it("keeps a tooltip inside the chart", () => {
    expect(tooltipShift(90)).toContain("-100%");
    expect(tooltipShift(10)).toBe("translateX(12px)");
    expect(tooltipShift(50)).toBe("translateX(-50%)");
  });
});

const POINTS: TimePoint[] = [
  {
    key: "a",
    title: "January 2026",
    tick: "01/2026",
    values: { v: 1, c: 1 },
    display: { v: "₪1", c: "₪1" },
  },
  {
    key: "b",
    title: "February 2026",
    tick: "02/2026",
    values: { v: 3, c: null },
    display: { v: "₪3", c: "₪2" },
    extra: [{ key: "g", label: "Gain", value: "+₪1" }],
    marks: [{ key: "buy", color: "red", direction: "up" }],
  },
  {
    key: "c",
    title: "March 2026",
    tick: "03/2026",
    values: { v: 2, c: 2 },
    display: { v: "₪2", c: "₪2" },
    marks: [{ key: "sell", color: "blue", direction: "down" }],
  },
];

describe("TimeChart", () => {
  const series = [
    { key: "v", label: "Value", color: "red", kind: "area" as const },
    { key: "c", label: "Deposits", color: "grey", kind: "dashed" as const },
  ];

  it("stacks areas when asked", () => {
    const two = [
      { key: "x", label: "X", color: "red", kind: "area" as const },
      { key: "y", label: "Y", color: "blue", kind: "area" as const },
    ];
    const points = [{ ...POINTS[0], values: { x: 1, y: 2 } } as TimePoint];
    expect(stackAreas(two, points, true).get("y")).toEqual([{ low: 1, high: 3 }]);
    expect(stackAreas(two, points, false).get("y")).toEqual([{ low: 0, high: 2 }]);
  });

  it("finds the point under the pointer", () => {
    const element = { getBoundingClientRect: () => ({ left: 0, width: 200 }) } as Element;
    expect(indexAt(element, 190, 3)).toBe(2);
    expect(indexAt(element, -5, 3)).toBe(0);
    expect(
      indexAt({ getBoundingClientRect: () => ({ left: 0, width: 0 }) } as Element, 5, 3),
    ).toBeNull();
  });

  it("moves through points with the keyboard and shows a tooltip", () => {
    render(
      <TimeChart
        series={series}
        points={POINTS}
        label="Chart"
        formatAxis={String}
        dir="ltr"
        stacked
      />,
    );
    const slider = screen.getByRole("slider", { name: "Chart" });
    expect(slider).toHaveAttribute("aria-valuetext", expect.stringContaining("March 2026"));
    expect(screen.getByText("01/2026")).toBeInTheDocument();
    expect(screen.getByText("02/2026")).toBeInTheDocument();
    fireEvent.focus(slider);
    expect(screen.getByRole("status")).toHaveTextContent("March 2026");
    fireEvent.keyDown(slider, { key: "ArrowLeft" });
    expect(screen.getByRole("status")).toHaveTextContent("February 2026");
    expect(screen.getByRole("status")).toHaveTextContent("Gain+₪1");
    fireEvent.keyDown(slider, { key: "Home" });
    expect(slider).toHaveAttribute("aria-valuenow", "0");
    fireEvent.keyDown(slider, { key: "ArrowRight" });
    fireEvent.keyDown(slider, { key: "End" });
    expect(slider).toHaveAttribute("aria-valuenow", "2");
    fireEvent.keyDown(slider, { key: "a" });
    fireEvent.keyDown(slider, { key: "Escape" });
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    fireEvent.blur(slider);
    expect(document.querySelectorAll("[data-mark]")).toHaveLength(2);
  });

  it("follows the pointer and leaves with it", () => {
    render(
      <TimeChart series={series} points={POINTS} label="Chart" formatAxis={String} dir="rtl" />,
    );
    const slider = screen.getByRole("slider");
    slider.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect;
    fireEvent.pointerMove(slider, { clientX: 10 });
    expect(screen.getByRole("status")).toHaveTextContent("January 2026");
    fireEvent.pointerDown(slider, { clientX: 290 });
    expect(screen.getByRole("status")).toHaveTextContent("March 2026");
    fireEvent.pointerLeave(slider, { pointerType: "mouse" });
  });

  describe("drag to zoom", () => {
    function setup() {
      const onZoom = vi.fn();
      const onResetZoom = vi.fn();
      render(
        <TimeChart
          series={series}
          points={POINTS}
          label="Chart"
          formatAxis={String}
          dir="rtl"
          onZoom={onZoom}
          onResetZoom={onResetZoom}
        />,
      );
      const slider = screen.getByRole("slider");
      slider.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect;
      return { slider, onZoom, onResetZoom };
    }

    it("zooms to the points between press and release, and shades them meanwhile", () => {
      const { slider, onZoom } = setup();
      fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
      fireEvent.pointerMove(slider, { clientX: 150, buttons: 1, pointerType: "mouse" });
      expect(screen.getByTestId("zoom-shade")).toBeInTheDocument();
      fireEvent.pointerUp(slider, { clientX: 290, pointerType: "mouse" });
      expect(onZoom).toHaveBeenCalledExactlyOnceWith("a", "c");
      expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
    });

    it("zooms when the drag runs right to left too", () => {
      const { slider, onZoom } = setup();
      fireEvent.pointerDown(slider, { clientX: 290, button: 0, pointerType: "pen" });
      fireEvent.pointerMove(slider, { clientX: 140, buttons: 1, pointerType: "pen" });
      fireEvent.pointerUp(slider, { clientX: 140, pointerType: "pen" });
      expect(onZoom).toHaveBeenCalledExactlyOnceWith("b", "c");
    });

    it("leaves a click, a short wobble and a drag back to the start alone", () => {
      const { slider, onZoom } = setup();
      fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
      fireEvent.pointerUp(slider, { clientX: 10, pointerType: "mouse" });
      fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
      fireEvent.pointerMove(slider, { clientX: 13, buttons: 1, pointerType: "mouse" });
      expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
      fireEvent.pointerUp(slider, { clientX: 13, pointerType: "mouse" });
      fireEvent.pointerDown(slider, { clientX: 150, button: 0, pointerType: "mouse" });
      fireEvent.pointerMove(slider, { clientX: 250, buttons: 1, pointerType: "mouse" });
      fireEvent.pointerUp(slider, { clientX: 150, pointerType: "mouse" });
      expect(onZoom).not.toHaveBeenCalled();
      // The click still showed the tooltip.
      expect(screen.getByRole("status")).toBeInTheDocument();
    });

    it("never starts a drag on touch or with another button", () => {
      const { slider, onZoom } = setup();
      fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "touch" });
      fireEvent.pointerMove(slider, { clientX: 290, pointerType: "touch" });
      expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
      fireEvent.pointerUp(slider, { clientX: 290, pointerType: "touch" });
      fireEvent.pointerDown(slider, { clientX: 10, button: 2, pointerType: "mouse" });
      fireEvent.pointerMove(slider, { clientX: 290, pointerType: "mouse" });
      fireEvent.pointerUp(slider, { clientX: 290, pointerType: "mouse" });
      expect(onZoom).not.toHaveBeenCalled();
      // A tap still moves the tooltip.
      fireEvent.pointerDown(slider, { clientX: 290, pointerType: "touch" });
      expect(screen.getByRole("status")).toHaveTextContent("March 2026");
      expect(slider).toHaveStyle({ touchAction: "pan-y" });
    });

    it("drops a drag on Escape or a cancelled pointer, and Escape then goes on", () => {
      const { slider, onZoom } = setup();
      fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
      fireEvent.pointerMove(slider, { clientX: 150, buttons: 1, pointerType: "mouse" });
      // Cancelling the drag handles the key (so a page-level reset doesn't also run).
      expect(fireEvent.keyDown(slider, { key: "Escape" })).toBe(false);
      expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
      fireEvent.pointerUp(slider, { clientX: 290, pointerType: "mouse" });
      fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
      fireEvent.pointerMove(slider, { clientX: 150, buttons: 1, pointerType: "mouse" });
      fireEvent.pointerCancel(slider, { clientX: 290, pointerType: "mouse" });
      expect(onZoom).not.toHaveBeenCalled();
      // With no drag, Escape bubbles up.
      expect(fireEvent.keyDown(slider, { key: "Escape" })).toBe(true);
    });

    it("drops a drag whose release was never heard, on a lost capture or a move with no button", () => {
      const { slider, onZoom } = setup();
      fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
      fireEvent.pointerMove(slider, { clientX: 150, buttons: 1, pointerType: "mouse" });
      expect(screen.getByTestId("zoom-shade")).toBeInTheDocument();
      fireEvent.lostPointerCapture(slider, { clientX: 150 });
      expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
      fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
      fireEvent.pointerMove(slider, { clientX: 150, buttons: 1, pointerType: "mouse" });
      // Back with the button up: hovering must not draw a shade.
      fireEvent.pointerMove(slider, { clientX: 290, buttons: 0, pointerType: "mouse" });
      expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
      fireEvent.pointerMove(slider, { clientX: 150, buttons: 0, pointerType: "mouse" });
      fireEvent.pointerUp(slider, { clientX: 290, pointerType: "mouse" });
      expect(onZoom).not.toHaveBeenCalled();
    });

    it("resets on a double-click, and ignores one when there is nothing to reset", () => {
      const { slider, onResetZoom } = setup();
      fireEvent.doubleClick(slider);
      expect(onResetZoom).toHaveBeenCalledOnce();
      render(
        <TimeChart series={series} points={POINTS} label="Plain" formatAxis={String} dir="ltr" />,
      );
      const plain = screen.getByRole("slider", { name: "Plain" });
      plain.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect;
      // Without a zoom callback nothing is dragged.
      fireEvent.pointerDown(plain, { clientX: 10, button: 0, pointerType: "mouse" });
      fireEvent.pointerMove(plain, { clientX: 290, pointerType: "mouse" });
      fireEvent.pointerUp(plain, { clientX: 290, pointerType: "mouse" });
      expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
      fireEvent.doubleClick(plain);
    });
  });

  it("copes with no points and one point", () => {
    const { unmount } = render(
      <TimeChart series={series} points={[]} label="Empty" formatAxis={String} dir="ltr" />,
    );
    const slider = screen.getByRole("slider");
    expect(slider).toHaveAttribute("aria-valuetext", "Empty");
    fireEvent.keyDown(slider, { key: "ArrowLeft" });
    unmount();
    render(
      <TimeChart
        series={series}
        points={POINTS.slice(0, 1)}
        label="One"
        formatAxis={String}
        dir="ltr"
      />,
    );
    fireEvent.focus(screen.getByRole("slider"));
    expect(screen.getByRole("status")).toHaveTextContent("January 2026");
  });
});

describe("BarChart", () => {
  const groups = [
    {
      key: "2025",
      year: 2025,
      label: "2025",
      note: "Inflation 3%",
      values: { m: 0.1, t: -0.05 },
      display: { m: "+10%", t: "-5%" },
      colors: { m: "green" },
      marker: { value: 0.03, display: "3%" },
    },
    {
      key: "2026",
      year: 2026,
      label: "2026 to date",
      values: { m: null, t: 0.02 },
      display: { t: "+2%" },
    },
  ];
  const series = [
    { key: "m", label: "XIRR", color: "blue" },
    { key: "t", label: "TWR", color: "blue", outlined: true },
  ];

  it("labels every bar, and shows a group's values on focus, hover and tap", () => {
    render(
      <BarChart
        series={series}
        groups={groups}
        marker={{ label: "Inflation", color: "orange" }}
        dir="ltr"
      />,
    );
    expect(screen.getByText("+10%")).toBeInTheDocument();
    expect(screen.getByText("Inflation 3%")).toBeInTheDocument();
    const first = screen.getByRole("button", { name: "2025, XIRR +10%, TWR -5%, Inflation 3%" });
    fireEvent.focus(first);
    expect(screen.getByRole("status")).toHaveTextContent("Inflation3%");
    fireEvent.blur(first);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    const second = screen.getByRole("button", { name: "2026 to date, XIRR —, TWR +2%" });
    fireEvent.mouseEnter(second);
    expect(screen.getByRole("status")).toHaveTextContent("2026 to date");
    fireEvent.mouseLeave(second.parentElement as HTMLElement);
    fireEvent.click(second);
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(document.querySelectorAll("[data-bar]")).toHaveLength(3);
  });

  it("drops the value labels on a phone", () => {
    render(<BarChart series={series} groups={groups} showLabels={false} dir="rtl" />);
    expect(screen.queryByText("+10%")).not.toBeInTheDocument();
  });

  describe("with many years", () => {
    const many = (n: number) =>
      Array.from({ length: n }, (_, i) => {
        const year = 2027 - n + i;
        return {
          key: String(year),
          year,
          label: i === n - 1 ? `${String(year)} to 15/11` : String(year),
          note: "Inflation 3%",
          values: { m: 0.1, t: 0.05 },
          display: { m: "+10%", t: "+5%" },
        };
      });

    beforeEach(() => {
      vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(
        new DOMRect(0, 0, 318, 280),
      );
      vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockReturnValue(704);
      // jsdom has no canvas: the widths are estimated.
      vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    });
    afterEach(() => {
      vi.restoreAllMocks();
    });

    it("thins the labels and leaves the notes and partial years to the tooltip", () => {
      render(<BarChart series={series} groups={many(17)} dir="rtl" />);
      expect(screen.queryByText("+10%")).not.toBeInTheDocument();
      expect(screen.queryByText("Inflation 3%")).not.toBeInTheDocument();
      expect(screen.getByText("2010")).toBeInTheDocument();
      expect(screen.getByText("2026")).toBeInTheDocument();
      expect(screen.queryByText("2025")).not.toBeInTheDocument();
      const last = screen.getByRole("button", { name: /^2026 to 15\/11, / });
      fireEvent.click(last);
      expect(screen.getByRole("status")).toHaveTextContent("2026 to 15/11");
    });

    describe("on a wide screen", () => {
      beforeEach(() => {
        vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(
          new DOMRect(0, 0, 1100, 280),
        );
      });

      it("shows every value with few years", () => {
        render(<BarChart series={series} groups={many(5)} dir="ltr" />);
        expect(screen.getAllByText("+10%")).toHaveLength(5);
        expect(screen.getAllByText("+5%")).toHaveLength(5);
      });

      it("leaves a value that would run into the taller bar beside it to the tooltip", () => {
        // 17 years: 53px each, where a bar takes 17px and "+10%" about 29px.
        render(<BarChart series={series} groups={many(17)} dir="ltr" />);
        expect(screen.getByText("2026 to 15/11")).toBeInTheDocument();
        expect(screen.getAllByText("+10%")).toHaveLength(17);
        expect(screen.queryByText("+5%")).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: /^2025, / }));
        expect(screen.getByRole("status")).toHaveTextContent("+5%");
      });

      it("leaves a total too wide for one line in its group to the tooltip", () => {
        const groups = many(17).map((g, i) => ({
          ...g,
          total: i === 3 ? "at least ₪ 2,924" : "₪ 2,924",
        }));
        render(<BarChart series={series} groups={groups} stacked totalLabel="Total" dir="ltr" />);
        expect(screen.getAllByText("₪ 2,924")).toHaveLength(16);
        expect(screen.queryByText("at least ₪ 2,924")).not.toBeInTheDocument();
      });
    });

    describe("drag to zoom", () => {
      function setup(n = 17) {
        const onZoom = vi.fn();
        const onResetZoom = vi.fn();
        render(
          <BarChart
            series={series}
            groups={many(n)}
            dir="rtl"
            onZoom={onZoom}
            onResetZoom={onResetZoom}
          />,
        );
        const row = screen.getByRole("button", { name: /^2026 to / }).parentElement as HTMLElement;
        return { row, onZoom, onResetZoom };
      }
      const mouse = { pointerType: "mouse", button: 0, buttons: 1 };

      it("picks the years between press and release, either way, and shades them", () => {
        const { row, onZoom } = setup();
        // 17 years in 318px: about 19px each.
        fireEvent.pointerDown(row, { ...mouse, clientX: 5 });
        fireEvent.pointerMove(row, { ...mouse, clientX: 60 });
        expect(screen.getByTestId("zoom-shade")).toBeInTheDocument();
        expect(screen.getByRole("status")).toHaveTextContent("2013");
        fireEvent.pointerUp(row, { ...mouse, clientX: 60 });
        expect(onZoom).toHaveBeenLastCalledWith("2010", "2013");
        expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
        fireEvent.pointerDown(row, { ...mouse, pointerType: "pen", clientX: 500 });
        fireEvent.pointerMove(row, { ...mouse, pointerType: "pen", clientX: 250 });
        fireEvent.pointerUp(row, { ...mouse, pointerType: "pen", clientX: 250 });
        expect(onZoom).toHaveBeenLastCalledWith("2023", "2026");
        expect(onZoom).toHaveBeenCalledTimes(2);
      });

      it("leaves touch, a click and a drag inside one year alone", () => {
        const { row, onZoom } = setup();
        const touch = { ...mouse, pointerType: "touch" };
        fireEvent.pointerDown(row, { ...touch, clientX: 5 });
        fireEvent.pointerMove(row, { ...touch, clientX: 200 });
        expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
        expect(screen.queryByRole("status")).not.toBeInTheDocument();
        fireEvent.pointerUp(row, { ...touch, clientX: 200 });
        fireEvent.pointerDown(row, { ...mouse, clientX: 5 });
        fireEvent.pointerUp(row, { ...mouse, clientX: 5 });
        fireEvent.pointerDown(row, { ...mouse, clientX: 2 });
        fireEvent.pointerMove(row, { ...mouse, clientX: 12 });
        fireEvent.pointerUp(row, { ...mouse, clientX: 12 });
        expect(onZoom).not.toHaveBeenCalled();
      });

      it("drops the drag on Escape wherever the focus is, and Escape then goes on", () => {
        const { row, onZoom } = setup();
        fireEvent.pointerDown(row, { ...mouse, clientX: 5 });
        fireEvent.pointerMove(row, { ...mouse, clientX: 100 });
        expect(fireEvent.keyDown(document.body, { key: "Escape" })).toBe(false);
        expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
        fireEvent.pointerUp(row, { ...mouse, clientX: 200 });
        expect(onZoom).not.toHaveBeenCalled();
        expect(fireEvent.keyDown(document.body, { key: "Escape" })).toBe(true);
      });

      it("picks no year scrolled out of sight, and resets on a double-click", () => {
        const { row, onZoom, onResetZoom } = setup(40);
        // The mocked box is the same for the row and the chart: 318px show the first 18 years.
        fireEvent.pointerDown(row, { ...mouse, clientX: 20 });
        fireEvent.pointerMove(row, { ...mouse, clientX: 600 });
        fireEvent.pointerUp(row, { ...mouse, clientX: 600 });
        expect(onZoom).toHaveBeenCalledExactlyOnceWith("1987", "2005");
        fireEvent.doubleClick(row);
        expect(onResetZoom).toHaveBeenCalledOnce();
      });

      it("drops a drag when the chart stops offering a zoom", () => {
        const chart = (onZoom?: () => void) => (
          <BarChart series={series} groups={many(17)} dir="ltr" onZoom={onZoom} />
        );
        const onZoom = vi.fn();
        const { rerender } = render(chart(onZoom));
        const row = screen.getByRole("button", { name: /^2026 to / }).parentElement as HTMLElement;
        fireEvent.pointerDown(row, { ...mouse, clientX: 5 });
        fireEvent.pointerMove(row, { ...mouse, clientX: 100 });
        expect(screen.getByTestId("zoom-shade")).toBeInTheDocument();
        rerender(chart());
        expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
        rerender(chart(onZoom));
        fireEvent.pointerUp(row, { ...mouse, clientX: 100 });
        expect(onZoom).not.toHaveBeenCalled();
      });

      it("drags nothing without a zoom callback", () => {
        render(<BarChart series={series} groups={many(17)} dir="ltr" />);
        const row = screen.getByRole("button", { name: /^2026 to / }).parentElement as HTMLElement;
        fireEvent.pointerDown(row, { ...mouse, clientX: 5 });
        fireEvent.pointerMove(row, { ...mouse, clientX: 100 });
        expect(screen.queryByTestId("zoom-shade")).not.toBeInTheDocument();
      });
    });

    it("scrolls from the latest year once the bars get too thin", () => {
      render(<BarChart series={series} groups={many(40)} showLabels={false} dir="rtl" />);
      const last = screen.getByRole("button", { name: /^2026 to 15\/11, / });
      const scroller = last.parentElement?.parentElement as HTMLElement;
      expect(scroller.style.overflowX).toBe("auto");
      expect(scroller.scrollLeft).toBe(704);
      // The tooltip follows its bar, and goes when the bar is scrolled out of sight.
      scroller.scrollLeft = 386;
      fireEvent.scroll(scroller);
      fireEvent.click(last);
      expect(screen.getByRole("status")).toHaveTextContent("2026 to 15/11");
      scroller.scrollLeft = 0;
      fireEvent.scroll(scroller);
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
    });
  });
});

describe("stacked bars", () => {
  const types = [
    { key: "a", label: "A", color: "red" },
    { key: "b", label: "B", color: "blue" },
    { key: "c", label: "C", color: "green" },
  ];

  it("stacks positives up and negatives down from zero", () => {
    expect(stackSegments(types, { a: 2, b: -1, c: 3 })).toEqual([
      { key: "a", low: 0, high: 2 },
      { key: "b", low: -1, high: 0 },
      { key: "c", low: 2, high: 5 },
    ]);
    expect(stackSegments(types, { a: 0, b: null })).toEqual([]);
  });

  it("draws one stack per group with its total", () => {
    render(
      <BarChart
        series={types}
        groups={[
          {
            key: "1",
            year: 2025,
            label: "2025",
            values: { a: 2, c: 3 },
            display: { a: "2", c: "3" },
            total: "5",
          },
        ]}
        stacked
        totalLabel="Total"
        dir="ltr"
      />,
    );
    expect(document.querySelectorAll("[data-bar]")).toHaveLength(2);
    expect(screen.getByText("5")).toBeInTheDocument();
    fireEvent.focus(screen.getByRole("button"));
    expect(screen.getByRole("status")).toHaveTextContent("Total5");
  });
});

describe("Donut and legends", () => {
  it("shows a total in the middle until a slice is picked, then its amount", () => {
    render(
      <Donut
        label="Split"
        idle={{ label: "Total exposure", value: "₪100" }}
        slices={[
          { key: "a", label: "A", weight: 1, display: "100%", amount: "₪100", color: "red" },
        ]}
      />,
    );
    expect(screen.getByText("Total exposure")).toBeInTheDocument();
    fireEvent.mouseEnter(screen.getByText("A").closest("li") as HTMLElement);
    expect(screen.queryByText("Total exposure")).not.toBeInTheDocument();
    expect(screen.getAllByText("₪100")).toHaveLength(2);
  });

  it("draws each share, lists it, and puts the hovered one in the middle", () => {
    render(
      <Donut
        label="By account"
        centerLabel="Largest"
        slices={[
          { key: "a", label: "A", weight: 0.7, display: "70%", amount: "₪70", color: "red" },
          { key: "b", label: "B", weight: 0.3, display: "30%", color: "blue" },
          { key: "c", label: "C", weight: 0, display: "0%", color: "green" },
        ]}
      />,
    );
    expect(screen.getByRole("img", { name: "By account" })).toBeInTheDocument();
    expect(screen.getByText("Largest")).toBeInTheDocument();
    expect(screen.queryByText("C")).not.toBeInTheDocument();
    const list = screen.getByRole("list");
    fireEvent.mouseEnter(within(list).getByText("B").closest("li") as HTMLElement);
    expect(screen.getAllByText("30%")).toHaveLength(2);
    fireEvent.mouseLeave(within(list).getByText("B").closest("li") as HTMLElement);
    const slice = document.querySelector('[data-slice="b"]') as Element;
    fireEvent.mouseEnter(slice);
    expect(screen.getAllByText("30%")).toHaveLength(2);
    fireEvent.mouseLeave(slice);
    expect(screen.getByText("₪70")).toBeInTheDocument();
  });

  it("draws every swatch kind, and tooltip rows with and without colour", () => {
    render(
      <>
        <Legend
          items={(["line", "dashed", "area", "bar", "outlined"] as const).map((kind) => ({
            key: kind,
            label: kind,
            color: "red",
            kind,
          }))}
        />
        <Swatch color="red" kind="bar" />
        <ChartTooltip
          title="T"
          xPercent={50}
          dir="ltr"
          rows={[
            { key: "a", label: "A", value: "1", color: "red", swatch: "line", strong: true },
            { key: "b", label: "B", value: "2", valueColor: "green", separated: true },
          ]}
        />
      </>,
    );
    expect(screen.getByRole("status")).toHaveTextContent("A1B2");
    expect(screen.getByText("outlined")).toBeInTheDocument();
  });
});
