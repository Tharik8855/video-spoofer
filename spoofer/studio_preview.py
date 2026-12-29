"""Temporary preview media. Only the small sample is retained in the browser."""
import json
import os
import subprocess
import tempfile

from flask import Response, jsonify, request
from .auth import require_pin
from .media import probe_video, hdr_to_sdr_filter
from .encoder import build_ffmpeg_command


def metrics(info, size):
    seconds = float(info.get("duration") or 0)
    return dict(width=info["width"], height=info["height"],
                codec=info["video_codec"], audio=info["audio_codec"] or "None",
                seconds=round(seconds, 2), mb=round(size/1e6, 2),
                mbps=round(size*8/seconds/1e6, 2) if seconds else 0)


def quality_summary(src, dst, info):
    try:
        return {"source": metrics(info, os.path.getsize(src)),
                "export": metrics(probe_video(dst), os.path.getsize(dst))}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def sample_stats(path):
    # Three one-second windows of the preview, sampled at four frames per second.
    raw = subprocess.check_output([
        'ffmpeg','-v','error','-i',path,'-vf','fps=4,scale=96:54,format=gray',
        '-t','3','-an','-f','rawvideo','-'
    ], timeout=15, stderr=subprocess.DEVNULL)
    step = 96*54*4
    stats = []
    for i in range(0,len(raw),step):
        pixels = raw[i:i+step]
        stats.append([round(sum(pixels)/len(pixels)/2.55),
                      round(100*sum(v<7 for v in pixels)/len(pixels),1),
                      round(100*sum(v>248 for v in pixels)/len(pixels),1)])
    return stats


def install(app):
    @app.post('/editing/<stage>')
    @require_pin
    def editing_sample(stage):
        file = request.files.get('video')
        if stage not in ('sample','render') or not file:
            return jsonify(error="Select a video first."), 400
        try:
            with tempfile.TemporaryDirectory(prefix='studio-preview-') as folder:
                src = os.path.join(folder, 'source')
                dst = os.path.join(folder, 'sample.mp4')
                file.save(src)
                info = probe_video(src)
                if not info['width']:
                    return jsonify(error="Could not read the selected video."), 400
                if stage == 'sample':
                    position = min(100,max(0,int(request.form.get('position',0))))
                    start = max(0,info['duration']-3)*position/100
                    vf = []
                    hdr = hdr_to_sdr_filter(info)
                    if hdr:
                        vf.append(hdr)
                    vf += ["scale=512:512:force_original_aspect_ratio=decrease:force_divisible_by=2", "setsar=1", "format=yuv420p"]
                    cmd = ['ffmpeg','-nostdin','-v','error','-threads','2','-filter_threads','1',
                           '-ss',str(start),'-t','3','-i',src,'-map','0:v:0','-map','0:a:0?',
                           '-map_metadata','-1','-map_chapters','-1','-vf',','.join(vf),
                           '-c:v','libx264','-preset','veryfast','-threads','2','-crf','13',
                           '-c:a','aac','-ar','48000','-ac','2','-t','3',
                           '-colorspace','bt709','-color_primaries','bt709','-color_trc','bt709',
                           '-movflags','+faststart',dst]
                else:
                    if max(info['width'],info['height']) > 512:
                        return jsonify(error="Reload the sample first."), 400
                    start = 0
                    # Run the same visual filters as a final export. Keep the
                    # preview small, in its original orientation, and at sample
                    # duration rather than applying delivery or trimming options.
                    form = request.form.to_dict()
                    form.update(device_preset="strip",native_mov="off",clean_container="off",
                                video_codec="h264",custom_filename="",location_preset="off",
                                graft_donor="off",lossless_copy="off",output_res="keep",
                                bitrate_cap="crf_unlim",crf="13",speed="1",trim_start="0",
                                trim_end="0",audio_pitch="0",audio_lowpass="20000",
                                ambient_noise="off",audio_tweak="off",
                                target_fps=form.get("target_fps","orig"))
                    cmd, ctx = build_ffmpeg_command(src, folder, "sample", form, info)
                    cmd[1:1] = ['-nostdin','-v','error']
                    dst = ctx['outp']
                subprocess.run(cmd, check=True, timeout=50, capture_output=True)
                with open(dst,'rb') as result:
                    response = Response(result.read(), mimetype="video/mp4")
                response.headers['Cache-Control']='no-store'
                response.headers['X-Studio-Stats']=json.dumps({
                    'metrics':metrics(info, os.path.getsize(src)), 'windows':sample_stats(dst),
                    'start':round(start,1)})
                return response
        except subprocess.CalledProcessError as error:
            app.logger.warning("Preview failed: %s", str(error.stderr)[-500:])
            return jsonify(error="Preview could not be rendered. Try a different sample."), 422
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return jsonify(error="Preview unavailable. Check the file or try a shorter clip."), 422

