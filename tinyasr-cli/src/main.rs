//! TinyASR for silentshorts/pipeline/tinyasr.py. Audio is raw mono 16 kHz s16le.
//!
//!   silentshorts-tinyasr words <model.tzf> <silero_vad.onnx> <audio> <lang> <threads>
//!       stdin: one piece per line, "<from> <to>" in samples. stdout: one JSON array per piece of {"w","s","e","j"}:
//!       a word, its start and end in seconds of the file, and whether it is written without a space before it.
//!   silentshorts-tinyasr lang <tinylid.bin> <silero_vad.onnx> <audio> <threads>
//!       stdout: {"lang","p"} of the first 30 s of speech, or {} when there is none.
use std::fs::File;
use std::io::{BufRead, Read, Seek, SeekFrom, Write};
use tinyasr::{Models, Transcription, Word, lid};

const RATE: usize = 16_000;
/// Silence put around a piece: without it the first word can be lost.
const LEAD: usize = RATE / 5;
const TAIL: usize = RATE / 2;
/// How much audio language identification looks for speech in.
const LANG_SECONDS: usize = 180;

type Res<T> = Result<T, Box<dyn std::error::Error>>;

fn read(file: &mut File, from: usize, to: usize) -> Res<Vec<f32>> {
    file.seek(SeekFrom::Start(from as u64 * 2))?;
    let mut raw = Vec::new();
    file.take((to.saturating_sub(from) * 2) as u64).read_to_end(&mut raw)?;
    Ok(raw.chunks_exact(2).map(|b| i16::from_le_bytes([b[0], b[1]]) as f32 / 32768.0).collect())
}

fn recognize(m: &Models, lang: &str, beam: usize, pcm: &[f32]) -> Res<Vec<Word>> {
    let mut t = Transcription::new(m, lang, beam)?;
    t.push(&[0.0; LEAD]);
    t.push(pcm);
    t.push(&[0.0; TAIL]);
    t.finish();
    Ok(t.flatten().collect())
}

/// The beam search is more accurate but can lose most of a piece of fast speech (dkaraush/tinyasr#91). Greedy
/// decoding does not, so it takes over when it heard over half as many words again.
fn piece(m: &Models, lang: &str, pcm: &[f32]) -> Res<Vec<Word>> {
    let beam = recognize(m, lang, tinyasr::DEFAULT_BEAM, pcm)?;
    let greedy = recognize(m, lang, 1, pcm)?;
    Ok(if beam.len() * 3 < greedy.len() * 2 { greedy } else { beam })
}

fn json(s: &str) -> String {
    let mut o = String::from("\"");
    for c in s.chars() {
        match c {
            '"' | '\\' => o.extend(['\\', c]),
            c if (c as u32) < 0x20 => o.push(' '),
            c => o.push(c),
        }
    }
    o + "\""
}

fn words(a: &[String]) -> Res<()> {
    let [model, vad, audio, lang, threads] = a else { return Err("words: 5 arguments".into()) };
    let mut m = Models::load_file(model, vad)?;
    m.set_threads(threads.parse()?);
    let mut file = File::open(audio)?;
    let mut out = std::io::stdout().lock();
    for line in std::io::stdin().lock().lines() {
        let line = line?;
        let n = line.split_whitespace().map(str::parse).collect::<Result<Vec<usize>, _>>()?;
        let [from, to] = n[..] else { return Err("a piece is 2 numbers".into()) };
        let off = from as f32 / RATE as f32 - LEAD as f32 / RATE as f32;
        let heard: Vec<String> = piece(&m, lang, &read(&mut file, from, to)?)?
            .iter()
            .map(|w| {
                let (s, e) = ((w.start + off).max(0.0), (w.end + off).max(0.0));
                format!("{{\"w\":{},\"s\":{s:.3},\"e\":{e:.3},\"j\":{}}}", json(&w.text), w.join)
            })
            .collect();
        writeln!(out, "[{}]", heard.join(","))?;
        out.flush()?;
    }
    Ok(())
}

fn lang(a: &[String]) -> Res<()> {
    let [model, vad, audio, threads] = a else { return Err("lang: 4 arguments".into()) };
    let mut m = lid::Model::from_file(model)?;
    m.set_vad(&std::fs::read(vad)?)?;
    m.set_threads(threads.parse()?);
    let pcm = read(&mut File::open(audio)?, 0, LANG_SECONDS * RATE)?;
    let speech = m.speech(&pcm).unwrap_or_default();
    if speech.len() < RATE {
        println!("{{}}");
        return Ok(());
    }
    let probs = m.predict_parallel(&speech, lid::Mode::Exact);
    let top: Vec<String> = m.top(&probs, 3).iter().map(|(l, p)| format!("{}:{p:.4}", json(l))).collect();
    println!("{{{}}}", top.join(","));
    Ok(())
}

fn main() {
    let a: Vec<String> = std::env::args().skip(1).collect();
    let done = match a.split_first() {
        Some((c, rest)) if c == "words" => words(rest),
        Some((c, rest)) if c == "lang" => lang(rest),
        _ => Err("usage: silentshorts-tinyasr words|lang ...".into()),
    };
    if let Err(e) = done {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
