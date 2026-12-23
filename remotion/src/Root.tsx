import React from "react";
import { Composition } from "remotion";
import { TweetCard } from "./compositions/TweetCard";
import { tweetCardPropsSchema } from "./lib/types";
import { TWEET_CARD_DEFAULTS } from "./lib/tweetCardDefaults";

export const RemotionRoot: React.FC = () => (
  <Composition
    id="TweetCard"
    schema={tweetCardPropsSchema}
    component={TweetCard}
    durationInFrames={1}
    fps={30}
    width={1080}
    height={1920}
    defaultProps={TWEET_CARD_DEFAULTS}
  />
);
