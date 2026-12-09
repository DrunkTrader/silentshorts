import React, { useEffect, useState } from "react";
import { AbsoluteFill, continueRender, delayRender, staticFile } from "remotion";
import { measureText } from "@remotion/layout-utils";
import type { TweetCardProps } from "../lib/types";

type Word = TweetCardProps["headline"]["words"][number];
type Token = { text: string; color: string; glue: boolean };

const EMOJI_FONT = `"Noto Color Emoji"`;
const stack = (family: string) => `"${family}", ${EMOJI_FONT}, sans-serif`;
const HEADLINE_START = 50;
const HEADLINE_FLOOR = 30;
const STATS_START = 30;
const STATS_FLOOR = 20;
const STATS_GAP_RATIO = 1.43;
const HEADLINE_LINES = 2;
const LINE_HEIGHT = 1.1;
const ELLIPSIS = "…";

const ICONS = [
  "M12 4C7.6 4 4 7.2 4 11.2c0 2.2 1.1 4.2 2.9 5.5V20l3.4-2.1c.5.1 1.1.2 1.7.2 4.4 0 8-3.2 8-7.2S16.4 4 12 4z",
  "M17 2l4 4-4 4M3 11V9a3 3 0 0 1 3-3h15M7 22l-4-4 4-4M21 13v2a3 3 0 0 1-3 3H3",
  "M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21.2l7.8-7.7 1-1.1a5.5 5.5 0 0 0 0-7.8z",
  "M12 15V3M7 8l5-5 5 5M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7",
];

const join = (tokens: Token[]) => tokens.map((t, i) => (i > 0 && !t.glue ? " " : "") + t.text).join("");

const widthOf = (tokens: Token[], size: number, family: string) =>
  measureText({ text: join(tokens), fontFamily: stack(family), fontSize: size, fontWeight: "400" }).width;

const wrap = (tokens: Token[], size: number, width: number, family: string): Token[][] => {
  const lines: Token[][] = [];
  let current: Token[] = [];
  for (const token of tokens) {
    const next = [...current, token];
    if (current.length === 0 || token.glue || widthOf(next, size, family) <= width) {
      current = next;
    } else {
      lines.push(current);
      current = [token];
    }
  }
  if (current.length) lines.push(current);
  return lines;
};

const clamp = (lines: Token[][], size: number, width: number, family: string, color: string): Token[][] => {
  if (lines.length <= HEADLINE_LINES) return lines;
  const kept = lines.slice(0, HEADLINE_LINES);
  const last = [...kept[HEADLINE_LINES - 1]];
  const ellipsis: Token = { text: ELLIPSIS, color, glue: true };
  while (last.length > 1 && widthOf([...last, ellipsis], size, family) > width) last.pop();
  kept[HEADLINE_LINES - 1] = [...last, ellipsis];
  return kept;
};

const fitHeadline = (
  words: Word[],
  width: number,
  family: string,
  start: number,
  first: string,
  rest: string,
  height: number,
): { size: number; lines: Token[][] } => {
  const tokens: Token[] = words.map((w) => ({ text: w.text, color: w.part === "first" ? first : rest, glue: !!w.glue }));
  for (let size = start; size >= HEADLINE_FLOOR; size -= 2) {
    const lines = wrap(tokens, size, width, family);
    if (lines.length <= HEADLINE_LINES && lines.length * size * LINE_HEIGHT <= height) return { size, lines };
  }
  return { size: HEADLINE_FLOOR, lines: clamp(wrap(tokens, HEADLINE_FLOOR, width, family), HEADLINE_FLOOR, width, family, rest) };
};

const fitStats = (items: TweetCardProps["stats"]["items"], width: number, family: string): number => {
  for (let size = STATS_START; size >= STATS_FLOOR; size -= 1) {
    const measure = (text: string, weight: string) =>
      measureText({ text, fontFamily: stack(family), fontSize: size, fontWeight: weight }).width;
    const total =
      items.reduce((sum, s) => sum + measure(s.value, "700") + measure(` ${s.label}`, "300"), 0) +
      Math.round(size * STATS_GAP_RATIO) * (items.length - 1);
    if (total <= width) return size;
  }
  return STATS_FLOOR;
};

const roundedRect = (x: number, y: number, w: number, h: number, r: number) =>
  r > 0
    ? `M${x + r},${y}h${w - 2 * r}a${r},${r} 0 0 1 ${r},${r}v${h - 2 * r}a${r},${r} 0 0 1 ${-r},${r}h${-(w - 2 * r)}a${r},${r} 0 0 1 ${-r},${-r}v${-(h - 2 * r)}a${r},${r} 0 0 1 ${r},${-r}z`
    : `M${x},${y}h${w}v${h}h${-w}z`;

const place = (b: { x: number; y: number; w: number; h: number }): React.CSSProperties => ({
  position: "absolute",
  left: b.x,
  top: b.y,
  width: b.w,
  height: b.h,
});

const Badge: React.FC<{ color: string }> = ({ color }) => (
  <svg width="34" height="34" viewBox="0 0 24 24" style={{ marginLeft: 10, flexShrink: 0 }}>
    <circle cx="12" cy="12" r="11" fill={color} />
    <path d="M7 12.5l3.2 3.2L17 8.8" fill="none" stroke="#fff" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);

export const TweetCard: React.FC<TweetCardProps> = (props) => {
  const { boxes, colors, profile, headline, footer, date, stats, watermark } = props;
  const [wait] = useState(() => delayRender("tweet-card-fonts"));
  const [fit, setFit] = useState<{ size: number; lines: Token[][]; statsSize: number } | null>(null);

  useEffect(() => {
    const load = props.fontFaces.map(async (f) => {
      const src = f.src.startsWith("data:") ? f.src : staticFile(f.src);
      try {
        const face = new FontFace(f.family, `url("${src}")`, { weight: f.weight });
        document.fonts.add(await face.load());
      } catch {
        return undefined;
      }
    });
    Promise.all(load).then(() => {
      setFit({
        ...fitHeadline(
          headline.words,
          boxes.headline.w,
          headline.font,
          headline.size ?? HEADLINE_START,
          headline.firstColor,
          headline.restColor,
          boxes.headline.h,
        ),
        statsSize: boxes.stats_row ? fitStats(stats.items, boxes.stats_row.w, stats.font) : STATS_START,
      });
      continueRender(wait);
    });
  }, [props, wait]);

  const win = boxes.window;
  const card = boxes.card;
  const ui = (family: string): React.CSSProperties => ({ fontFamily: stack(family) });
  const dividers = Object.keys(boxes).filter((k) => k.startsWith("divider"));
  const wmRight = watermark.position.endsWith("right");

  return (
    <AbsoluteFill>
      <svg width="1080" height="1920" style={{ position: "absolute", inset: 0 }}>
        <path
          fillRule="evenodd"
          fill={colors.background}
          d={`${roundedRect(card.x, card.y, card.w, card.h, 0)}${roundedRect(win.x, win.y, win.w, win.h, props.windowRadius)}`}
        />
      </svg>

      <div
        style={{
          ...place(boxes.avatar),
          borderRadius: "50%",
          overflow: "hidden",
          background: "linear-gradient(135deg,#3b82f6,#8b5cf6)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          color: "#fff",
          fontWeight: 700,
          fontSize: 40,
          ...ui(profile.font),
        }}
      >
        {profile.avatar ? (
          <img src={profile.avatar} style={{ width: "100%", height: "100%", objectFit: "cover" }} />
        ) : (
          Array.from(profile.name.trim())[0] ?? "?"
        )}
      </div>

      <div style={{ ...place(boxes.name_row), display: "flex", alignItems: "center", color: colors.text, fontWeight: 700, fontSize: 28, ...ui(profile.font) }}>
        <span style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis", minWidth: 0 }}>{profile.name}</span>
        {profile.showBadge ? <Badge color={profile.badgeColor} /> : null}
      </div>
      <div
        style={{
          ...place(boxes.handle),
          display: "flex",
          alignItems: "center",
          color: colors.secondary,
          fontWeight: 400,
          fontSize: 26,
          whiteSpace: "nowrap",
          overflow: "hidden",
          textOverflow: "ellipsis",
          ...ui(profile.font),
        }}
      >
        {profile.handle}
      </div>
      {boxes.menu_dots ? (
        <svg {...{ style: place(boxes.menu_dots) }} viewBox="0 0 36 12">
          {[6, 18, 30].map((cx) => (
            <circle key={cx} cx={cx} cy={6} r={3.2} fill={colors.secondary} />
          ))}
        </svg>
      ) : null}

      {fit ? (
        <div style={{ ...place(boxes.headline), display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", ...ui(headline.font), fontSize: fit.size, fontWeight: 400, lineHeight: `${fit.size * LINE_HEIGHT}px`, textAlign: "center" }}>
          {fit.lines.map((line, i) => (
            <div key={i} style={{ whiteSpace: "pre", textShadow: "0 2px 6px rgba(0,0,0,0.6)" }}>
              {line.map((t, j) => (
                <span key={j} style={{ color: t.color }}>
                  {j > 0 && !t.glue ? " " : ""}
                  {t.text}
                </span>
              ))}
            </div>
          ))}
        </div>
      ) : null}

      {boxes.footer_line ? (
        <div style={{ ...place(boxes.footer_line), display: "flex", alignItems: "center", justifyContent: "center", color: footer.color, fontSize: footer.size, whiteSpace: "nowrap", ...ui(footer.font) }}>
          {footer.text}
        </div>
      ) : null}
      {boxes.date_line ? (
        <div style={{ ...place(boxes.date_line), display: "flex", alignItems: "center", color: colors.secondary, fontSize: 26, fontWeight: 300, whiteSpace: "nowrap", ...ui(date.font) }}>
          {date.text}
        </div>
      ) : null}
      {dividers.map((k) => (
        <div key={k} style={{ ...place(boxes[k]), background: colors.divider }} />
      ))}
      {boxes.stats_row ? (
        <div style={{ ...place(boxes.stats_row), display: "flex", alignItems: "center", gap: Math.round((fit?.statsSize ?? STATS_START) * STATS_GAP_RATIO), fontSize: fit?.statsSize ?? STATS_START, whiteSpace: "nowrap", overflow: "hidden", ...ui(stats.font) }}>
          {stats.items.map((s) => (
            <span key={s.label}>
              <span style={{ color: colors.text, fontWeight: 700 }}>{s.value}</span>
              <span style={{ color: colors.secondary, fontWeight: 300 }}> {s.label}</span>
            </span>
          ))}
        </div>
      ) : null}
      {boxes.icon_row ? (
        <div style={{ ...place(boxes.icon_row), display: "flex" }}>
          {ICONS.map((d) => (
            <div key={d} style={{ flex: 1, display: "flex", justifyContent: "center", paddingTop: 17 }}>
              <svg width="46" height="46" viewBox="0 0 24 24" fill="none" stroke={colors.text} strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
                <path d={d} />
              </svg>
            </div>
          ))}
        </div>
      ) : null}

      {watermark.enabled ? (
        <div
          style={{
            ...place(boxes.watermark),
            display: "flex",
            alignItems: "center",
            justifyContent: wmRight ? "flex-end" : "flex-start",
            color: "#fff",
            opacity: watermark.opacity,
            fontSize: 24,
            fontWeight: 300,
            textShadow: "0 0 3px rgba(0,0,0,0.45)",
            ...ui(watermark.font),
          }}
        >
          <span style={{ minWidth: 0, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{watermark.text}</span>
        </div>
      ) : null}
    </AbsoluteFill>
  );
};
