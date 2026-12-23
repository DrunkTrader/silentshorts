import { z } from "zod";

const boxSchema = z.object({
  x: z.number(),
  y: z.number(),
  w: z.number().positive(),
  h: z.number().positive(),
});

export const tweetCardPropsSchema = z.object({
  boxes: z.record(z.string(), boxSchema),
  fontFaces: z.array(z.object({ family: z.string(), src: z.string(), weight: z.string() })),
  colors: z.object({ background: z.string(), text: z.string(), secondary: z.string(), divider: z.string() }),
  windowRadius: z.number(),
  profile: z.object({
    name: z.string(),
    handle: z.string(),
    avatar: z.string().nullable(),
    showBadge: z.boolean(),
    badgeColor: z.string(),
    font: z.string(),
  }),
  headline: z.object({
    words: z.array(z.object({ text: z.string(), part: z.enum(["first", "rest"]), glue: z.boolean().optional() })),
    firstColor: z.string(),
    restColor: z.string(),
    font: z.string(),
    size: z.number().nullable(),
  }),
  footer: z.object({ text: z.string(), font: z.string(), size: z.number(), color: z.string() }),
  date: z.object({ text: z.string(), font: z.string() }),
  stats: z.object({ items: z.array(z.object({ value: z.string(), label: z.string() })), font: z.string() }),
  watermark: z.object({
    enabled: z.boolean(),
    text: z.string(),
    position: z.string(),
    opacity: z.number(),
    font: z.string(),
  }),
});

export type TweetCardProps = z.infer<typeof tweetCardPropsSchema>;
