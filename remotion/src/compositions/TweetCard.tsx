import React, { useEffect, useState } from "react";
import {
  AbsoluteFill,
  continueRender,
  delayRender,
  staticFile,
} from "remotion";
import { measureText } from "@remotion/layout-utils";
import type { TweetCardProps } from "../lib/types";

const HEADLINE_FONT = "TweetCardHeadline";
const FONT_STACK = `${HEADLINE_FONT}, "Noto Color Emoji", sans-serif`;
const UI_FONT = `"Liberation Sans", Arial, Helvetica, sans-serif`;
const YELLOW = "#FFD400";
const MUTED = "#71767b";
const CARD_FILL = "#0b0b0d";
const CARD_STROKE = "#2f3336";
const RADIUS = 36;
const HOLE_RADIUS = 22;
const PADDING = 32;
const MAX_LINES = 2;

const roundedRect = (x: number, y: number, w: number, h: number, r: number): string =>
  `M${x + r},${y}H${x + w - r}A${r},${r} 0 0 1 ${x + w},${y + r}V${y + h - r}` +
  `A${r},${r} 0 0 1 ${x + w - r},${y + h}H${x + r}A${r},${r} 0 0 1 ${x},${y + h - r}` +
  `V${y + r}A${r},${r} 0 0 1 ${x + r},${y}Z`;

const wrap = (text: string, size: number, width: number): string[] => {
  const lines: string[] = [];
  let current = "";
  for (const word of text.split(/\s+/).filter(Boolean)) {
    const next = current ? `${current} ${word}` : word;
    const fits =
      measureText({ text: next, fontFamily: FONT_STACK, fontSize: size, fontWeight: "800" }).width <= width;
    if (fits || !current) {
      current = next;
    } else {
      lines.push(current);
      current = word;
    }
  }
  if (current) lines.push(current);
  return lines;
};

const fitHeadline = (text: string, width: number): { size: number; lines: string[] } => {
  for (let size = 64; size >= 34; size -= 2) {
    const lines = wrap(text, size, width);
    if (lines.length <= MAX_LINES) return { size, lines };
  }
  return { size: 34, lines: wrap(text, 34, width).slice(0, MAX_LINES) };
};

const formatCount = (n: number): string => {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1).replace(/\.0$/, "")}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1).replace(/\.0$/, "")}K`;
  return String(n);
};

const Badge: React.FC = () => (
  <svg width="34" height="34" viewBox="0 0 24 24" style={{ marginLeft: 10, flexShrink: 0 }}>
    <circle cx="12" cy="12" r="11" fill="#1d9bf0" />
    <path d="M7 12.5l3.2 3.2L17 8.8" fill="none" stroke="#fff" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);

const ICONS = [
  "M4 5h16v10H10l-4 4v-4H4z",
  "M5 8h12l-3-3M19 16H7l3 3",
  "M12 20s-7-4.6-7-10a4 4 0 0 1 7-2.4A4 4 0 0 1 19 10c0 5.4-7 10-7 10z",
  "M7 4h10v16l-5-4-5 4z",
  "M12 15V4M7.5 8.5L12 4l4.5 4.5M5 13v6h14v-6",
];

const Avatar: React.FC<{ src: string | null; name: string }> = ({ src, name }) => (
  <div
    style={{
      width: 96,
      height: 96,
      borderRadius: 48,
      overflow: "hidden",
      flexShrink: 0,
      background: "linear-gradient(135deg,#3b82f6,#8b5cf6)",
      display: "flex",
      alignItems: "center",
      justifyContent: "center",
      color: "#fff",
      fontFamily: UI_FONT,
      fontWeight: 700,
      fontSize: 44,
    }}
  >
    {src ? <img src={src} style={{ width: "100%", height: "100%", objectFit: "cover" }} /> : (name.trim()[0] ?? "?").toUpperCase()}
  </div>
);

export const TweetCard: React.FC<TweetCardProps> = (props) => {
  const { card, window: win } = props;
  const textWidth = card.w - PADDING * 2;
  const [fit, setFit] = useState<{ size: number; lines: string[] } | null>(null);
  const [wait] = useState(() => delayRender("tweet-card-font"));

  useEffect(() => {
    const face = new FontFace(HEADLINE_FONT, `url(${staticFile("fonts/Montserrat-ExtraBold.ttf")})`, { weight: "800" });
    face
      .load()
      .then((loaded) => document.fonts.add(loaded))
      .catch(() => undefined)
      .then(() => {
        setFit(fitHeadline(props.headline.toUpperCase(), textWidth));
        continueRender(wait);
      });
  }, [props.headline, textWidth, wait]);

  const footerTop = win.y + win.h;
  const stats: Array<[number, string]> = [
    [props.retweets, "Retweets"],
    [props.quoteTweets, "Quote Tweets"],
    [props.likes, "Likes"],
  ];

  return (
    <AbsoluteFill style={{ fontFamily: UI_FONT }}>
      <svg width="1080" height="1920" style={{ position: "absolute", inset: 0 }}>
        <path
          fillRule="evenodd"
          fill={CARD_FILL}
          stroke={CARD_STROKE}
          strokeWidth={2}
          d={`${roundedRect(card.x, card.y, card.w, card.h, RADIUS)}${roundedRect(win.x, win.y, win.w, win.h, HOLE_RADIUS)}`}
        />
      </svg>

      <div style={{ position: "absolute", left: card.x + PADDING, top: card.y + PADDING, width: textWidth, display: "flex", alignItems: "center", gap: 22 }}>
        <Avatar src={props.avatar} name={props.profileName} />
        <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
          <div style={{ display: "flex", alignItems: "center", color: "#fff", fontWeight: 700, fontSize: 42 }}>
            <span style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{props.profileName}</span>
            {props.showBadge ? <Badge /> : null}
          </div>
          <div style={{ color: MUTED, fontSize: 34 }}>{props.handle}</div>
        </div>
      </div>

      {fit ? (
        <div style={{ position: "absolute", left: card.x + PADDING, top: card.y + 150, width: textWidth, fontFamily: FONT_STACK, fontWeight: 800, fontSize: fit.size, lineHeight: 1.18 }}>
          {fit.lines.map((line, i) => (
            <div key={i} style={{ color: i % 2 === 0 ? YELLOW : "#fff", whiteSpace: "nowrap" }}>
              {line}
            </div>
          ))}
        </div>
      ) : null}

      <div style={{ position: "absolute", left: win.x + win.w - 22, top: win.y + 18, transform: "translateX(-100%)", color: "rgba(255,255,255,0.6)", fontSize: 26, fontWeight: 700, textShadow: "0 1px 4px rgba(0,0,0,0.8)" }}>
        {props.handle}
      </div>

      <div style={{ position: "absolute", left: card.x + PADDING, top: footerTop + 22, width: textWidth, display: "flex", flexDirection: "column", gap: 18 }}>
        <div style={{ color: "#fff", fontSize: 40, fontWeight: 700 }}>Like &amp; Subscribe Please</div>
        {props.dateLine ? <div style={{ color: MUTED, fontSize: 28 }}>{props.dateLine}</div> : null}
        {props.showStats ? (
          <div style={{ display: "flex", gap: 32, color: MUTED, fontSize: 28, borderTop: `2px solid ${CARD_STROKE}`, paddingTop: 18 }}>
            {stats.map(([n, label]) => (
              <span key={label}>
                <b style={{ color: "#fff" }}>{formatCount(n)}</b> {label}
              </span>
            ))}
          </div>
        ) : null}
        <div style={{ display: "flex", justifyContent: "space-between", borderTop: `2px solid ${CARD_STROKE}`, paddingTop: 22 }}>
          {ICONS.map((d) => (
            <svg key={d} width="44" height="44" viewBox="0 0 24 24" fill="none" stroke={MUTED} strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
              <path d={d} />
            </svg>
          ))}
        </div>
      </div>
    </AbsoluteFill>
  );
};
