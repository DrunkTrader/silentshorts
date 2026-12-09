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
const CARD_FILL = "#000";
const DIVIDER = "#2f3336";
const PADDING = 40;
const MAX_LINES = 2;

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

const Badge: React.FC = () => (
  <svg width="34" height="34" viewBox="0 0 24 24" style={{ marginLeft: 10, flexShrink: 0 }}>
    <circle cx="12" cy="12" r="11" fill="#1d9bf0" />
    <path d="M7 12.5l3.2 3.2L17 8.8" fill="none" stroke="#fff" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);

const ICONS = [
  "M12 4C7.6 4 4 7.2 4 11.2c0 2.2 1.1 4.2 2.9 5.5V20l3.4-2.1c.5.1 1.1.2 1.7.2 4.4 0 8-3.2 8-7.2S16.4 4 12 4z",
  "M17 2l4 4-4 4M3 11V9a3 3 0 0 1 3-3h15M7 22l-4-4 4-4M21 13v2a3 3 0 0 1-3 3H3",
  "M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21.2l7.8-7.7 1-1.1a5.5 5.5 0 0 0 0-7.8z",
  "M12 15V3M7 8l5-5 5 5M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7",
];

const Avatar: React.FC<{ src: string | null; name: string }> = ({ src, name }) => (
  <div
    style={{
      width: 88,
      height: 88,
      borderRadius: 44,
      overflow: "hidden",
      flexShrink: 0,
      background: "linear-gradient(135deg,#3b82f6,#8b5cf6)",
      display: "flex",
      alignItems: "center",
      justifyContent: "center",
      color: "#fff",
      fontFamily: UI_FONT,
      fontWeight: 700,
      fontSize: 40,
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
  const cardBottom = card.y + card.h;
  const stats: Array<[string, string]> = [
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
          d={`M${card.x},${card.y}h${card.w}v${card.h}h${-card.w}zM${win.x},${win.y}h${win.w}v${win.h}h${-win.w}z`}
        />
      </svg>

      <div style={{ position: "absolute", left: card.x + PADDING, top: card.y + 36, width: textWidth, display: "flex", alignItems: "center", gap: 22 }}>
        <Avatar src={props.avatar} name={props.profileName} />
        <div style={{ display: "flex", flexDirection: "column", minWidth: 0, flex: 1 }}>
          <div style={{ display: "flex", alignItems: "center", color: "#fff", fontWeight: 700, fontSize: 38 }}>
            <span style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>{props.profileName}</span>
            {props.showBadge ? <Badge /> : null}
          </div>
          <div style={{ color: MUTED, fontSize: 32 }}>{props.handle}</div>
        </div>
        <div style={{ color: MUTED, fontSize: 40, fontWeight: 700, letterSpacing: 2, alignSelf: "flex-start", marginTop: 6 }}>...</div>
      </div>

      {fit ? (
        <div style={{ position: "absolute", left: card.x + PADDING, top: card.y + 146, width: textWidth, fontFamily: FONT_STACK, fontWeight: 800, fontSize: fit.size, lineHeight: 1.18 }}>
          {fit.lines.map((line, i) => (
            <div key={i} style={{ color: i % 2 === 0 ? YELLOW : "#fff", whiteSpace: "nowrap" }}>
              {line}
            </div>
          ))}
        </div>
      ) : null}

      <div style={{ position: "absolute", left: card.x + PADDING, top: footerTop, width: textWidth, height: cardBottom - footerTop, display: "flex", flexDirection: "column", color: MUTED, fontSize: 30 }}>
        <div style={{ height: 72, display: "flex", alignItems: "center" }}>{props.dateLine}</div>
        {props.showStats ? (
          <div style={{ height: 88, display: "flex", alignItems: "center", gap: 36, borderTop: `2px solid ${DIVIDER}`, borderBottom: `2px solid ${DIVIDER}` }}>
            {stats.map(([n, label]) => (
              <span key={label}>
                <b style={{ color: "#fff" }}>{n}</b> {label}
              </span>
            ))}
          </div>
        ) : (
          <div style={{ borderTop: `2px solid ${DIVIDER}` }} />
        )}
        <div style={{ flex: 1, display: "flex", alignItems: "center", justifyContent: "space-between", padding: "0 28px" }}>
          {ICONS.map((d) => (
            <svg key={d} width="46" height="46" viewBox="0 0 24 24" fill="none" stroke={MUTED} strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
              <path d={d} />
            </svg>
          ))}
        </div>
      </div>

      <div style={{ position: "absolute", left: win.x + win.w - 22, top: win.y + 18, transform: "translateX(-100%)", color: "rgba(255,255,255,0.6)", fontSize: 26, fontWeight: 700, textShadow: "0 1px 4px rgba(0,0,0,0.8)" }}>
        {props.handle}
      </div>
    </AbsoluteFill>
  );
};
