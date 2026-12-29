"""Frame-level regression tests; runnable with unittest or pytest."""
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from spoofer.encoder import build_ffmpeg_command, generate_batch_configs, run_ffmpeg_with_fallback
from spoofer.media import has_hevc_encoder, probe_video

WIDTH, HEIGHT = 240, 320
BASE = dict(device_preset="strip",native_mov="off",clean_container="off",
            video_codec="h264",location_preset="off",speed="1",trim_start="0",
            trim_end="0",audio_pitch="0",audio_lowpass="20000",output_res="keep",
            target_fps="orig",crf="13")


def mean_delta(a, b):
    assert len(a) == len(b)
    return sum(abs(x-y) for x,y in zip(a,b))/len(a)


class BatchVisualTests(unittest.TestCase):
    def test_batch_uses_selected_values_and_mirror_count(self):
        random.seed(1)
        manual = dict(grain="19",grain_style="uniform",temporal_grain="off",
                      brightness="0.08",contrast="1.40",saturation="0.25",
                      shutter_blur="0.8",drift_px="20",target_fps="60",
                      crop_pct="3",edit_warmth="55",edit_film="18",edit_smooth="on")
        variants = generate_batch_configs(manual, 3, 1, "crisp")
        for cfg in variants:
            for k,v in manual.items():
                self.assertEqual(cfg[k],v)
        self.assertEqual(sum(v["hflip"]=="on" for v in variants),1)
        all_mirrored = generate_batch_configs(dict(manual,hflip="on"),3,0,"balanced")
        self.assertTrue(all(v["hflip"]=="on" for v in all_mirrored))

    def test_visual_adjustments_override_lossless(self):
        info = dict(width=WIDTH,height=HEIGHT,duration=2,video_duration=2,
                    sample_rate=48000,has_audio=False,video_codec="h264",
                    audio_codec="",frame_rate="30/1")
        cmd,_ = build_ffmpeg_command("source.mp4","/tmp","none",dict(BASE,lossless_copy="on"),info)
        self.assertEqual(cmd[cmd.index("-c:v")+1],"copy")
        cmd,ctx = build_ffmpeg_command("source.mp4","/tmp","visual",dict(BASE,lossless_copy="on",hflip="on"),info)
        self.assertIn("hflip",cmd[cmd.index("-vf")+1])
        self.assertIn("render_note",ctx["summary"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
class RenderedVisualTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.src = str(Path(cls.folder.name)/"source.mp4")
        subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i",
                        f"testsrc2=s={WIDTH}x{HEIGHT}:r=30:d=1.2,eq=saturation=0.55",
                        "-c:v","libx264","-crf","12","-colorspace","bt709",
                        "-color_primaries","bt709","-color_trc","bt709",
                        "-pix_fmt","yuv420p",cls.src],check=True)
        cls.info=probe_video(cls.src)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def render(self, name, **settings):
        ok,err,ctx=run_ffmpeg_with_fallback(self.src,self.folder.name,name,
                                          {**BASE,**settings},self.info,None)
        self.assertTrue(ok,err)
        raw=subprocess.check_output(["ffmpeg","-v","error","-i",ctx["outp"],
                                     "-an","-pix_fmt","yuv420p","-f","rawvideo","-"])
        frame_size=WIDTH*HEIGHT*3//2
        self.assertEqual(len(raw)%frame_size,0)
        return raw,ctx

    def test_visible_controls_in_rendered_frames(self):
        neutral,_=self.render("neutral")
        low,_=self.render("grain5",grain="5")
        high,_=self.render("grain15",grain="15")
        self.assertGreater(mean_delta(neutral,low),0.7)
        self.assertGreater(mean_delta(neutral,high),mean_delta(neutral,low))
        film,_=self.render("film",edit_film="30")
        self.assertGreater(mean_delta(neutral,film),1)
        bright,_=self.render("bright",brightness="0.10")
        self.assertGreater(mean_delta(neutral,bright),4)
        gray,_=self.render("gray",saturation="0")
        ysize=WIDTH*HEIGHT
        self.assertLess(mean_delta(gray[ysize:ysize*3//2],bytes([128])*(ysize//2)),2)
        warm,_=self.render("warm",edit_warmth="100")
        self.assertGreater(mean_delta(neutral,warm),0.5)
        self.assertGreater(mean_delta(warm[ysize:ysize*3//2],bytes([128])*(ysize//2)),4)
        blur,_=self.render("blur",shutter_blur="1")
        self.assertGreater(mean_delta(neutral,blur),0.4)
        smooth,_=self.render("smooth",edit_smooth="on")
        self.assertGreater(mean_delta(neutral,smooth),0.3)
        mirror,ctx=self.render("mirror",hflip="on",lossless_copy="on")
        self.assertTrue(ctx["summary"]["mirrored"])
        y=neutral[:ysize]
        flipped=b"".join(y[i:i+WIDTH][::-1] for i in range(0,ysize,WIDTH))
        self.assertLess(mean_delta(mirror[:ysize],flipped),mean_delta(mirror[:ysize],y)*0.25)

    def test_rendered_batch_retains_color_grain_and_mirror(self):
        manual = dict(BASE,grain="5",grain_style="cmos",temporal_grain="on",
                      saturation="0",brightness="0.08",contrast="1",
                      shutter_blur="0.4",drift_px="0",crop_pct="0",rotate_deg="0",
                      lens_curve="0",split_tone="0",chroma_shift="0",resample_pct="100",
                      vignette="0",sharpen="0",hflip="on")
        variant=generate_batch_configs(manual,1,0,"balanced")[0]
        raw,ctx=self.render("batch",**variant)
        ysize=WIDTH*HEIGHT
        self.assertTrue(ctx["summary"]["mirrored"])
        self.assertTrue(ctx["summary"]["grain"].startswith("5 "))
        self.assertIn("Saturation 0.00",ctx["summary"]["visual"])
        self.assertLess(mean_delta(raw[ysize:ysize*3//2],bytes([128])*(ysize//2)),2)

    def test_mirror_in_mov(self):
        raw,ctx=self.render("mov",device_preset="iphone12pro",native_mov="on",
                            clean_container="on",iphone_sideways="on",hflip="on",
                            video_codec="hevc" if has_hevc_encoder() else "h264")
        neutral,_=self.render("neutral_mov_comparison")
        ysize=WIDTH*HEIGHT
        y=neutral[:ysize]
        flipped=b"".join(y[i:i+WIDTH][::-1] for i in range(0,ysize,WIDTH))
        self.assertTrue(ctx["summary"]["mirrored"])
        self.assertLess(mean_delta(raw[:ysize],flipped),mean_delta(raw[:ysize],y)*0.25)


if __name__ == "__main__":
    unittest.main()
