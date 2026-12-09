import type { TweetCardProps } from "./types";

export const TWEET_CARD_DEFAULTS: TweetCardProps = {
  "boxes": {
    "card": {
      "x": 30,
      "y": 432,
      "w": 1020,
      "h": 1056
    },
    "window": {
      "x": 44,
      "y": 674,
      "w": 992,
      "h": 570
    },
    "header": {
      "x": 30,
      "y": 432,
      "w": 1020,
      "h": 112
    },
    "avatar": {
      "x": 52,
      "y": 444,
      "w": 88,
      "h": 88
    },
    "menu_dots": {
      "x": 992,
      "y": 464,
      "w": 36,
      "h": 12
    },
    "name_row": {
      "x": 162,
      "y": 456,
      "w": 818,
      "h": 40
    },
    "handle": {
      "x": 162,
      "y": 496,
      "w": 818,
      "h": 38
    },
    "headline": {
      "x": 58,
      "y": 556,
      "w": 964,
      "h": 112
    },
    "footer_line": {
      "x": 52,
      "y": 1244,
      "w": 976,
      "h": 42
    },
    "divider1": {
      "x": 52,
      "y": 1286,
      "w": 976,
      "h": 2
    },
    "stats_row": {
      "x": 52,
      "y": 1288,
      "w": 976,
      "h": 92
    },
    "divider2": {
      "x": 52,
      "y": 1380,
      "w": 976,
      "h": 2
    },
    "icon_row": {
      "x": 52,
      "y": 1382,
      "w": 976,
      "h": 104
    },
    "captions_area": {
      "x": 60,
      "y": 1163,
      "w": 960,
      "h": 47
    },
    "watermark": {
      "x": 834,
      "y": 1083,
      "w": 180,
      "h": 36
    }
  },
  "fontFaces": [
    {
      "family": "Figtree",
      "src": "fonts/Figtree-Variable.ttf",
      "weight": "300 900"
    },
    {
      "family": "Archivo Black",
      "src": "fonts/ArchivoBlack-Regular.ttf",
      "weight": "400"
    },
    {
      "family": "Liberation Serif",
      "src": "fonts/LiberationSerif-Regular.ttf",
      "weight": "400"
    }
  ],
  "colors": {
    "background": "#000000",
    "text": "#FFFFFF",
    "secondary": "#9AA0A6",
    "divider": "#333639"
  },
  "windowRadius": 0,
  "profile": {
    "name": "Your Channel",
    "handle": "@yourchannel",
    "avatar": null,
    "showBadge": false,
    "badgeColor": "#1d9bf0",
    "font": "Figtree"
  },
  "headline": {
    "words": [
      {
        "text": "AOKIJI",
        "part": "first"
      },
      {
        "text": "COULDN'T",
        "part": "first"
      },
      {
        "text": "STAND",
        "part": "first"
      },
      {
        "text": "AFTER",
        "part": "first"
      },
      {
        "text": "THE",
        "part": "first"
      },
      {
        "text": "DUEL",
        "part": "first"
      },
      {
        "text": "BUT",
        "part": "rest"
      },
      {
        "text": "AKAINU",
        "part": "rest"
      },
      {
        "text": "LET",
        "part": "rest"
      },
      {
        "text": "HIM",
        "part": "rest"
      },
      {
        "text": "LIVE",
        "part": "rest"
      },
      {
        "text": "💀",
        "part": "rest",
        "glue": true
      }
    ],
    "firstColor": "#FFD400",
    "restColor": "#FFFFFF",
    "font": "Archivo Black",
    "size": null
  },
  "footer": {
    "text": "Like & Subscribe Please 😊",
    "font": "Liberation Serif",
    "size": 30,
    "color": "#FFFFFF"
  },
  "date": {
    "text": "10:03 AM · Apr 16, 2025 · Twitter for iPhone",
    "font": "Figtree"
  },
  "stats": {
    "items": [
      {
        "value": "11.0K",
        "label": "Retweets"
      },
      {
        "value": "1.4K",
        "label": "Quote Tweets"
      },
      {
        "value": "325.7K",
        "label": "Likes"
      }
    ],
    "font": "Figtree"
  },
  "watermark": {
    "enabled": true,
    "text": "@yourchannel",
    "position": "bottom-right",
    "opacity": 0.6,
    "font": "Figtree"
  }
};
