import React from "react";
import { AbsoluteFill, Html5Video, Sequence, useCurrentFrame, useVideoConfig } from "remotion";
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

interface SourceProps {
  sourceUrl: string;
  source: { width: number; height: number };
  // "full" | "track" | "auto" (the layout each focus point suggests)
  framing: string;
  focus: { t: number; x: number; layout: string }[];
  // Share of the picture above the source's own burned-in subtitles.
  keep: number;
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
          ) : (
            <SourceSpan span={span} {...source} />
          )}
        </Sequence>
      ))}
      {subtitles && <Subtitles config={subtitles} />}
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
  const layer = (box: React.CSSProperties, video: React.ReactNode) => (
    <div style={{ position: "absolute", overflow: "hidden", ...box }}>
      <div style={{ width: "100%", height: `${100 / keep}%` }}>{video}</div>
    </div>
  );
  return (
    <AbsoluteFill style={{ overflow: "hidden" }}>
      {backdrop && (
        <AbsoluteFill style={{ filter: "blur(12px)", visibility: layout === "track" ? "hidden" : "visible" }}>
          {layer(frameBox("track", picture, out), <Footage src={sourceUrl} trimBefore={trimBefore} muted />)}
        </AbsoluteFill>
      )}
      {layer(frameBox(layout, picture, out, point.x), <Footage src={sourceUrl} trimBefore={trimBefore} />)}
    </AbsoluteFill>
  );
};
