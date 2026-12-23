import React from "react";
import { AbsoluteFill, Freeze, Html5Video, Sequence, useCurrentFrame, useVideoConfig } from "remotion";
import { focusAt, focusWithin, frameBox } from "../../lib/editPreview.js";
import type { SubtitleConfig } from "../lib/types";
import { Subtitles } from "./Subtitles";

interface Span {
  from: number;
  frames: number;
  clean: boolean;
  start: number;
  at: number;
}

interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
}

interface SourceProps {
  sourceUrl: string;
  source: { width: number; height: number };
  // "full" | "track" | "auto" (the layout each focus point suggests)
  framing: string;
  focus: { t: number; x: number; layout: string }[];
  // Share of the picture above the source's own burned-in subtitles.
  keep: number;
  // The Tweet Card a render draws around this material, where it has one.
  card: { card: Box; window: Box; radius: number } | null;
}

export interface ClipEditProps extends SourceProps {
  spans: Span[];
  cleanUrl: string | null;
  subtitles: SubtitleConfig | null;
}

const FILL: React.CSSProperties = { width: "100%", height: "100%", objectFit: "cover" };

// The browser's own <video>, not @remotion/media: every span opens its file
// again, and only the browser does that from its cache.
const Footage: React.FC<{ src: string; trimBefore: number; muted?: boolean }> = (props) => (
  <Html5Video {...props} pauseWhenBuffering style={FILL} />
);

/** A clip edit before it is rendered: the spans of editPreview.planSpans played
 *  back to back, with the captions on top. */
export const ClipEdit: React.FC<Record<string, unknown>> = (rawProps) => {
  const { spans, cleanUrl, subtitles, ...source } = rawProps as unknown as ClipEditProps;
  const { fps } = useVideoConfig();
  return (
    <AbsoluteFill style={{ backgroundColor: "#000" }}>
      {spans.map((span, i) => (
        <Sequence key={i} from={span.from} durationInFrames={span.frames} premountFor={fps}>
          {span.clean && cleanUrl ? (
            <Footage src={cleanUrl} trimBefore={Math.round(span.at * fps)} />
          ) : source.card && cleanUrl ? (
            <CardSpan span={span} cleanUrl={cleanUrl} {...source} card={source.card} />
          ) : (
            <SourceSpan span={span} {...source} />
          )}
        </Sequence>
      ))}
      {subtitles && <Subtitles config={subtitles} />}
    </AbsoluteFill>
  );
};

// Part of a video: `box` is where the picture above `keep` goes.
const Picture: React.FC<{ box: React.CSSProperties; keep: number; children: React.ReactNode }> = ({
  box, keep, children,
}) => (
  <div style={{ position: "absolute", overflow: "hidden", ...box }}>
    <div style={{ width: "100%", height: `${100 / keep}%` }}>{children}</div>
  </div>
);

/** New material inside a Tweet Card: the card itself is a still of the clean
 *  clip, with the source playing in its window and behind it. */
const CardSpan: React.FC<SourceProps & { span: Span; cleanUrl: string; card: NonNullable<SourceProps["card"]> }> = ({
  span, cleanUrl, sourceUrl, source, keep, card: { card, window: win, radius },
}) => {
  const { fps, width, height } = useVideoConfig();
  const picture = { width: source.width, height: source.height * keep };
  const trimBefore = Math.round(span.at * fps);
  return (
    <AbsoluteFill style={{ overflow: "hidden" }}>
      <AbsoluteFill style={{ filter: "blur(60px)" }}>
        <Picture box={frameBox("track", picture, { width, height })} keep={keep}>
          <Footage src={sourceUrl} trimBefore={trimBefore} muted />
        </Picture>
      </AbsoluteFill>
      <AbsoluteFill
        style={{ clipPath: `inset(${card.y}px ${width - card.x - card.w}px ${height - card.y - card.h}px ${card.x}px)` }}
      >
        <Freeze frame={0}>
          <Footage src={cleanUrl} trimBefore={0} muted />
        </Freeze>
      </AbsoluteFill>
      <div
        style={{ position: "absolute", overflow: "hidden", left: win.x, top: win.y, width: win.w, height: win.h, borderRadius: radius }}
      >
        <Picture box={frameBox("track", picture, { width: win.w, height: win.h })} keep={keep}>
          <Footage src={sourceUrl} trimBefore={trimBefore} />
        </Picture>
      </div>
    </AbsoluteFill>
  );
};

const SourceSpan: React.FC<SourceProps & { span: Span }> = ({
  span, sourceUrl, source, framing, focus, keep,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height } = useVideoConfig();
  const samples = focusWithin(focus, span.start, span.start + span.frames / fps);
  const point = focusAt(samples, span.start + frame / fps);
  const layout = framing === "full" ? "wide" : framing === "track" ? "track" : point.layout;
  const picture = { width: source.width, height: source.height * keep };
  const out = { width, height };
  const trimBefore = Math.round(span.at * fps);
  // The backdrop stays mounted for the whole span: mounting it on each layout
  // change would flash while its video loads.
  const backdrop = framing === "full" || (framing === "auto" && samples.some((p) => p.layout !== "track"));
  return (
    <AbsoluteFill style={{ overflow: "hidden" }}>
      {backdrop && (
        <AbsoluteFill style={{ filter: "blur(12px)", visibility: layout === "track" ? "hidden" : "visible" }}>
          <Picture box={frameBox("track", picture, out)} keep={keep}>
            <Footage src={sourceUrl} trimBefore={trimBefore} muted />
          </Picture>
        </AbsoluteFill>
      )}
      <Picture box={frameBox(layout, picture, out, point.x)} keep={keep}>
        <Footage src={sourceUrl} trimBefore={trimBefore} />
      </Picture>
    </AbsoluteFill>
  );
};
