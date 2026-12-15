import { useEffect, useRef, useState } from "react";
import { analyzeRegion } from "./api";
import { font, color, radius, labelStyle, SCENARIO_META } from "./theme";

// Same decades as the year slider (2030–2150, step 10) so the current-year bar
// always lines up with the slider value.
const YEARS = Array.from({ length: 13 }, (_, i) => 2030 + i * 10);
const BAR_AREA_HEIGHT = 72;

const fmt = (n) => {
    if (n == null) return "—";
    if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(0) + "k";
    return String(n);
};

// Affected-population-over-time bar chart for the current viewport.
// Re-fetches /analyze_region for each sampled decade when the view, scenario,
// or percentile changes. Additive and self-contained — does not touch the
// live flood-tile pipeline.
export default function PopulationChart({ bbox, scenario, percentile, currentYear, landMotion = true }) {
    const [data, setData] = useState(null);   // [{ year, pop }]
    const [loading, setLoading] = useState(false);
    const controllerRef = useRef(null);

    const lonSpan = bbox ? Math.abs(bbox.lon_max - bbox.lon_min) : 0;
    const latSpan = bbox ? Math.abs(bbox.lat_max - bbox.lat_min) : 0;
    const tooBroad = lonSpan > 40 || latSpan > 40;

    useEffect(() => {
        if (!bbox || tooBroad) {
            setData(null);
            return;
        }
        const handle = setTimeout(async () => {
            if (controllerRef.current) controllerRef.current.abort();
            const controller = new AbortController();
            controllerRef.current = controller;
            setLoading(true);
            try {
                const results = await Promise.all(
                    YEARS.map((y) =>
                        analyzeRegion(bbox, { scenario, year: y, percentile, landMotion }, { signal: controller.signal })
                            .then((r) => ({ year: y, pop: r.dataset?.estimated_population_affected ?? null }))
                            .catch(() => ({ year: y, pop: null }))
                    )
                );
                if (!controller.signal.aborted) setData(results);
            } finally {
                if (!controller.signal.aborted) setLoading(false);
            }
        }, 500);
        return () => clearTimeout(handle);
    }, [bbox?.lon_min, bbox?.lat_min, bbox?.lon_max, bbox?.lat_max, scenario, percentile, landMotion, tooBroad]);

    if (!bbox || tooBroad) return null;

    const maxPop = data ? Math.max(1, ...data.map((d) => d.pop ?? 0)) : 1;
    const current = data?.find((d) => d.year === currentYear);

    return (
        <div style={{ marginTop: 12, padding: "14px 14px 10px", background: color.surface, borderRadius: radius.card }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 8 }}>
                <span style={labelStyle}>Exposure over time</span>
                <span style={{ fontFamily: font.mono, fontSize: 10, color: color.faint, whiteSpace: "nowrap" }}>
                    {SCENARIO_META[scenario]?.code || scenario} · {percentile}th pct
                </span>
            </div>

            <div style={{ display: "flex", alignItems: "baseline", gap: 6, marginTop: 8, minHeight: 24 }}>
                <span style={{ fontFamily: font.display, fontSize: 22, fontWeight: 600, color: color.danger, lineHeight: 1 }}>
                    {fmt(current?.pop)}
                </span>
                <span style={{ fontSize: 12, color: color.subtle }}>people in {currentYear}</span>
            </div>

            <div
                role="img"
                aria-label={data
                    ? `Estimated population affected by year: ${data.map((d) => `${d.year} ${fmt(d.pop)}`).join(", ")}`
                    : "Loading population trend"}
                style={{
                    display: "flex", alignItems: "flex-end", gap: 3, height: BAR_AREA_HEIGHT, marginTop: 12,
                    opacity: loading && data ? 0.5 : 1, transition: "opacity 0.2s",
                }}
            >
                {(data || YEARS.map((year) => ({ year, pop: null }))).map(({ year, pop }) => {
                    const h = pop != null ? Math.max(3, (pop / maxPop) * BAR_AREA_HEIGHT) : 3;
                    const isCurrent = year === currentYear;
                    return (
                        <div
                            key={year}
                            title={data ? `${year}: ${pop != null ? pop.toLocaleString() : "no data"} people` : undefined}
                            style={{
                                flex: 1, height: h, borderRadius: "3px 3px 0 0",
                                background: pop == null ? color.line : isCurrent ? color.ocean : "#BFD3DF",
                                transition: "height 0.3s ease, background 0.2s",
                            }}
                        />
                    );
                })}
            </div>
            <div style={{ height: 1, background: color.line }} />
            <div style={{ display: "flex", justifyContent: "space-between", fontFamily: font.mono, fontSize: 10, color: color.faint, marginTop: 4 }}>
                <span>2030</span><span>2090</span><span>2150</span>
            </div>
            {loading && !data && (
                <div style={{ fontSize: 11.5, color: color.subtle, marginTop: 6 }}>Loading trend…</div>
            )}
        </div>
    );
}
