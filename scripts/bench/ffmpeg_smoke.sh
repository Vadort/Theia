#!/bin/sh
# Vérification fonctionnelle de FFmpeg dans une image (après retrait des pilotes GPU) : chaque traitement du
# Theia est exécuté réellement. Usage : docker run --rm -v $PWD:/bench:ro --entrypoint sh <image> /bench/ffmpeg_smoke.sh
set -eu
cd "$(mktemp -d)"
ok() { echo "OK   $1"; }
ffmpeg -v error -f lavfi -i testsrc2=duration=3:size=1920x1080:rate=25 -f lavfi -i sine=duration=3:sample_rate=48000 \
  -vf setfield=tff -c:v mpeg2video -pix_fmt yuv422p -flags +ilme+ildct -b:v 20M -c:a pcm_s24le -f mxf src.mxf && ok "source MXF MPEG-2 4:2:2 entrelacée"
ffprobe -v error -show_entries stream=codec_name,r_frame_rate,field_order -of csv=p=0 src.mxf | head -2 | tr '\n' ' '; echo; ok "ffprobe"
ffmpeg -v error -i src.mxf -map 0:v:0 -map '0:a:0?' -vf "yadif=deint=interlaced,scale=-2:'trunc(min(720,ih)/2)*2'" -c:v libx264 -profile:v high \
  -pix_fmt yuv420p -crf 28 -preset veryfast -c:a aac -ac 2 -ar 48000 -movflags +faststart -write_tmcd 0 -f mp4 proxy.mp4 && ok "proxy H.264/AAC MP4"
ffmpeg -v error -ss 1 -i src.mxf -frames:v 1 -vf "scale='min(320,iw)':-2" -q:v 3 thumb.jpg && ok "vignette JPEG"
ffmpeg -v error -i src.mxf -map 0:v:0 -map '0:a?' -vf "scale=1920:1080,fps=25" -c:v mpeg2video -pix_fmt yuv422p -b:v 50M -minrate 50M -maxrate 50M \
  -bufsize 17825792 -g 12 -c:a pcm_s24le -ar 48000 -f mxf pivot.mxf && ok "pivot MXF XDCAM HD422"
ffmpeg -v error -i src.mxf -map 0:v:0 -vf scale=1920:1080 -c:v dnxhd -profile:v dnxhr_hq -pix_fmt yuv422p -f mxf dnx.mxf && ok "pivot MXF DNxHR HQ"
ffmpeg -v error -i src.mxf -map 0:v:0 -vf scale=1920:1080 -c:v prores_ks -profile:v 2 -pix_fmt yuv422p10le -f mov prores.mov && ok "pivot ProRes 422"
ffmpeg -v error -i src.mxf -map 0:v:0 -c:v libx264 -preset veryfast -f hls -hls_time 2 -hls_segment_type fmp4 -hls_playlist_type event live.m3u8 && ok "HLS fMP4 (proxy en direct)"
ffmpeg -hide_banner -protocols 2>/dev/null | grep -qw srt && ok "protocole SRT disponible"
