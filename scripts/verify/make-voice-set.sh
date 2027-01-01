#!/bin/bash
# Synthetic voice set for wake/STT checks: 20x «Джарвис» (5 rates x 4 pitches), 10 commands,
# each mixed with two backgrounds (music-like chord+pink noise, brown hum) at -20/-10/-5 dB.
# Output: voice-set/{clean,noisy}/*.wav, 16 kHz mono s16. Replace clean/ with real recordings later.
set -e
D="$(cd "$(dirname "$0")" && pwd)/voice-set"; mkdir -p "$D/clean" "$D/noisy"; cd "$D"
i=0; for r in 140 160 180 200 220; do for pb in 35 45 55 65; do i=$((i+1)); n=$(printf "wake-%02d" $i)
  say -v Milena -r $r -o /tmp/$n.aiff "[[pbas $pb]]Джарвис"; ffmpeg -loglevel error -y -i /tmp/$n.aiff -ar 16000 -ac 1 -sample_fmt s16 clean/$n.wav; done; done
j=0; while IFS= read -r c; do j=$((j+1)); n=$(printf "cmd-%02d" $j)
  say -v Milena -r 175 -o /tmp/$n.aiff "$c"; ffmpeg -loglevel error -y -i /tmp/$n.aiff -ar 16000 -ac 1 -sample_fmt s16 clean/$n.wav; echo "$n|$c"; done > commands.txt <<'EOF'
Сколько времени?
Какая погода завтра?
Поставь таймер на пять минут
Включи музыку
Стоп
Сделай тише
Что ты умеешь?
Расскажи короткий анекдот
Выключи свет на кухне
Сколько будет двадцать семь умножить на три?
EOF
ffmpeg -loglevel error -y -f lavfi -i "aevalsrc=0.25*sin(2*PI*220*t)*(0.6+0.4*sin(2*PI*2*t))+0.2*sin(2*PI*277*t)+0.2*sin(2*PI*330*t)+0.1*sin(2*PI*110*t*(1+0.01*sin(t))):s=16000:d=30" -f lavfi -i "anoisesrc=c=pink:r=16000:a=0.15:d=30" -filter_complex amix=inputs=2:normalize=0 -ac 1 -sample_fmt s16 bg-music.wav
ffmpeg -loglevel error -y -f lavfi -i "anoisesrc=c=brown:r=16000:a=0.3:d=30" -ac 1 -sample_fmt s16 bg-hum.wav
for f in clean/*.wav; do b=$(basename $f .wav); for bg in music hum; do for lvl in -20 -10 -5; do
  ffmpeg -loglevel error -y -i $f -i bg-$bg.wav -filter_complex "[1]volume=${lvl}dB[b];[0]apad=pad_dur=0.5[a];[a][b]amix=inputs=2:duration=first:normalize=0" -ar 16000 -ac 1 -sample_fmt s16 noisy/$b-$bg$lvl.wav; done; done; done
echo "clean=$(ls clean | wc -l) noisy=$(ls noisy | wc -l)"
