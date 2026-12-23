"""Temporary preview media. Only the small sample is retained in the browser."""
import json
import os
import subprocess
import tempfile

from flask import Response, jsonify, request
from .auth import require_pin
from .media import probe_video, hdr_to_sdr_filter
from .editing import picture, sound, grain_filters, enabled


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
                cmd = ['ffmpeg','-nostdin','-v','error','-threads','2','-filter_threads','1']
                vf, af = [], []
                if stage == 'sample':
                    position = min(100,max(0,int(request.form.get('position',0))))
                    start = max(0,info['duration']-3)*position/100
                    cmd += ['-ss',str(start)]
                    hdr = hdr_to_sdr_filter(info)
                    if hdr:
                        vf.append(hdr)
                    vf += ["scale=512:512:force_original_aspect_ratio=decrease:force_divisible_by=2", "setsar=1", "fps=24"]
                else:
                    if max(info['width'],info['height']) > 512:
                        return jsonify(error="Reload the sample first."), 400
                    start = 0
                    vf = picture(request.form)
                    if enabled(request.form, 'smooth'):
                        vf.append('format=yuv420p,framerate=fps=30:scene=8.2')
                    vf.extend(grain_filters(request.form,info['width'],info['height']))
                    af = sound(request.form)
                cmd += ['-t','3','-i',src,'-map','0:v:0','-map','0:a:0?',
                        '-map_metadata','-1','-map_chapters','-1','-vf',','.join(vf+['format=yuv420p'])]
                if af and info['has_audio']:
                    cmd += ['-af',','.join(af)]
                cmd += ['-c:v','libx264','-preset','veryfast','-threads','2','-crf','16',
                        '-c:a','aac','-ar','48000','-ac','2','-t','3','-movflags','+faststart',dst]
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
