// Pure: how the raw lines of a job read in the log.

// Tools talking to themselves: useful when a download fails, noise otherwise.
const DEBUG = /^(\[debug\]|\[pot|TIMING |[WI]\d{4} |INFO: |original url = )|absl::/;
const SPEECH = /^\[\d+\.\d+s -> /; // a transcribed sentence may well say "failed"
const ERROR = /^\s*(❌|error\b)|\berror:|\bfailed\b|^Traceback/i;

const clock = (t) => (t ? new Date(t * 1000).toLocaleTimeString() : '');

export function logLines(logs, times = []) {
  return logs.map((raw, n) => {
    // A progress bar redraws its line with \r: only what is left of it counts.
    const text = raw.slice(raw.lastIndexOf('\r') + 1);
    const debug = DEBUG.test(text);
    return { n, text, time: clock(times?.[n]), debug, error: !debug && !SPEECH.test(text) && ERROR.test(text) };
  });
}
