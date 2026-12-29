// Editing controls are appended after the main form initializes. Only edit_* values
// are included in a saved look, never file paths, coordinates or delivery settings.
const editor = (() => {
  const sections = {
    Grade: [["warmth","Warmth",-100,100],["tint","Green tint",-100,100],["mid","Midtone curve",-100,100]],
    Light: [["ev","Exposure",-2,2,.05," EV"],["shadows","Shadows",-100,100],["lights","Highlights",-100,100]],
    Grain: [["film","Film grain",0,40],["size","Texture",["Fine","Coarse"]],["colored","Colored grain"]],
    Repair: [["denoise","Denoise",0,100,1,"%"],["detail","Adaptive sharpening",0,100,1,"%"],["flicker","Reduce flicker"],["blocks","Soften blocks"],["banding","Reduce banding"]],
    Motion: [["smooth","Smooth frame transitions"]],
    Audio: [["reduce","Noise reduction",0,30,1," dB"],["bass","Bass",-12,12,1," dB"],["voice","Voice",-12,12,1," dB"],["air","Treble",-12,12,1," dB"],["normalize","Normalize to −16 LUFS"]]
  };
  const hints = {
    Grade:"Adjust white balance and the middle of the tone curve.",
    Light:"Lower highlights to soften bright areas. Raise shadows to reveal dark tones.",
    Grain:"Adds a film-grain layer over Texture grain. Leave colored grain off for monochrome.",
    Repair:"Use light sharpening after denoising to preserve natural edges.",
    Motion:"Blends neighboring frames at the same or lower frame rate; interpolates frames when increasing FPS.",
    Audio:"These edits require an audio track and are skipped if you remove audio."
  };
  const visualKeys = ["grain","grain_style","temporal_grain","vignette","crop_pct",
    "brightness","contrast","saturation","sharpen","shutter_blur","chroma_shift",
    "lens_curve","split_tone","rotate_deg","drift_px","resample_pct","target_fps","hflip"];
  const fields=[];
  const value = el => el.type==="checkbox" ? el.checked : el.value;
  function show(name) {
    for(const b of $("editNav").children){
      b.setAttribute("aria-pressed",String(name===b.textContent));
      $(b.getAttribute("aria-controls")).hidden=name!==b.textContent;
    }
    $("editHint").textContent=hints[name];
  }
  for(const [name,settings] of Object.entries(sections)){
    const page=document.createElement("div"),button=document.createElement("button");
    button.type="button"; button.textContent=name; page.id="editPage"+name;
    button.setAttribute("aria-controls",page.id);
    button.onclick=()=>show(name);
    $("editNav").append(button); $("editSliders").append(page);
    for(const [key,title,lo,hi,step=1,unit=""] of settings){
      const label=document.createElement("label");
      const el=document.createElement(Array.isArray(lo)?"select":"input");
      el.name=el.id="edit_"+key;
      label.textContent=title;
      if(Array.isArray(lo)){
        lo.forEach(v=>el.add(new Option(v,v.toLowerCase())));
        label.append(el);
      }else if(lo===undefined){
        el.type="checkbox";label.prepend(el);
      }else{
        el.type="range";el.min=lo;el.max=hi;el.step=step;el.value=0;
        const out=document.createElement("output");
        out.setAttribute("for",el.id);
        el.refresh=()=>out.textContent=el.value+unit;
        label.append(out,el);
      }
      fields.push({el,initial:value(el)});
      el.addEventListener("input",()=>changed());
      page.append(label);
    }
  }
  show("Grade");
  const storageKey="videoStudio.editing.v1";
  let library = [], current=null, sample=null, originalStats=null, timer, requestId=0, pending, audio="Muted";
  try{
    const stored=JSON.parse(localStorage.getItem(storageKey)||"[]");
    if(Array.isArray(stored))library=stored.filter(x=>x && typeof x.name==="string" && x.values);
  }catch{}
  function listPresets(index=-1){
    const select=$("editLibrary");select.length=1;
    library.forEach((v,i)=>select.add(new Option(v.name,String(i))));
    select.selectedIndex=index+1;$("editRemove").hidden=index<0;
  }
  function persist(next,index,message){
    try{localStorage.setItem(storageKey,JSON.stringify(next));}
    catch{$("editMessage").textContent="Browser storage unavailable. Preset not saved.";return false;}
    library=next;listPresets(index);$("editMessage").textContent=message;return true;
  }
  function restore(values){
    for(const {el,initial} of fields){
      const v=values[el.name]??initial;
      if(el.type==="checkbox")el.checked=v===true;
      else el.value=v;
    }
    changed(true);
  }
  $("editLibrary").onchange=()=>{
    const i=$("editLibrary").selectedIndex-1;
    $("editRemove").hidden=i<0;
    if(i>=0) restore(library[i].values);
  };
  $("editSave").onclick=()=>{$("editSaveRow").hidden=false;$("editName").focus()};
  $("editCancel").onclick=()=>$("editSaveRow").hidden=true;
  $("editName").onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();$("editConfirm").click()}};
  $("editConfirm").onclick=()=>{
    const name=$("editName").value.trim();
    if(!name||library.some(v=>v.name===name)){
      $("editMessage").textContent="Enter a unique preset name.";return;
    }
    const values=Object.fromEntries(fields.map(({el})=>[el.name,value(el)]));
    if(persist([...library,{name,values}],library.length,"Editing preset saved in this browser.")){
      $("editSaveRow").hidden=true;$("editName").value="";
    }
  };
  $("editRemove").onclick=()=>{
    const i=$("editLibrary").selectedIndex-1;
    if(i>=0 && confirm("Delete this saved preset?"))persist(library.filter((_,k)=>k!==i),-1,"Preset deleted.");
  };
  $("editReset").onclick=()=>{listPresets();restore({})};
  function changed(keep=false){
    if(!keep)listPresets();
    $("editMessage").textContent="";
    let count=0;
    for(const {el,initial} of fields){el.refresh?.();if(value(el)!==initial)count++}
    $("effectCount").textContent=count?count+" active":"No edits";
    if(sample){
      clearTimeout(timer);
      $("editStatus").textContent="Updating preview…";
      timer=setTimeout(render,500);
    }
  }
  function previewOrientation(){
    const count=Math.max(1,+$("batch_count").value||1);
    const mirrored=mode==="batch"?($("hflip").checked?count:Math.max(0,Math.min(count,+$("batch_mirrored").value||0))):0;
    $("previewOrientation").hidden=mode!=="batch"||mirrored===0||mirrored===count;
    return mode==="batch"?(mirrored===count||(mirrored>0&&$("previewOrientation").value==="mirror")):$("hflip").checked;
  }
  $("previewOrientation").onchange=refreshVisualPreview;
  function refreshVisualPreview(){
    previewOrientation();
    if(sample && !isProcessing){
      clearTimeout(timer);
      $("editStatus").textContent="Updating preview…";
      timer=setTimeout(render,500);
    }
  }
  form.addEventListener("input",e=>{
    if(visualKeys.includes(e.target.id)||["batch_count","batch_mirrored"].includes(e.target.id))refreshVisualPreview();
  });
  document.addEventListener("visualadjustment",refreshVisualPreview);
  const left=$("preOriginal"),right=$("preEdited");
  function release(v){
    v.pause();if(v.src.startsWith("blob:"))URL.revokeObjectURL(v.src);
    v.removeAttribute("src");v.load();
  }
  function stop(){
    ++requestId;pending?.abort();pending=null;clearTimeout(timer);
    sample=null;originalStats=null;release(left);release(right);
    $("previewBody").hidden=true;$("playEdits").textContent="Play";
    $("editStatus").textContent="Choose a clip to preview up to 3 seconds of visual adjustments.";
  }
  function queue(){
    const select=$("sampleFile");select.length=0;
    selectedFiles.forEach((file,i)=>select.add(new Option(file.name,String(i))));
    select.hidden=selectedFiles.length<2;
    const i=selectedFiles.indexOf(current);
    if(i>=0)select.selectedIndex=i;
    else{stop();current=selectedFiles[0]||null;}
    if(current&&!sample)$("editStatus").textContent="Preview up to 3 seconds of visual adjustments before export.";
  }
  const status=msg=>$("editStatus").textContent=msg;
  function compareStats(final){
    const avg=(stats,i)=>stats.windows.reduce((sum,w)=>sum+w[i],0)/Math.max(stats.windows.length,1);
    const m=originalStats.metrics;
    const n=avg(originalStats,0), bright=avg(originalStats,2), dark=avg(originalStats,1);
    const tips=[];
    if(n<35)tips.push("Try raising shadows.");
    if(n>70||bright>3)tips.push("Try lowering highlights.");
    if(dark>5 && n>=35)tips.push("Check dark areas for lost detail.");
    if(!tips.length)tips.push("No strong exposure imbalance in this sample.");
    const windows=originalStats.windows.map((w,i)=>Math.round(w[0])+"%").join(" · ");
    $("sceneReport").textContent=m.width+"×"+m.height+" · "+m.seconds+" s · "+m.mb+" MB · "+m.mbps+" Mbps\n"+
      "Brightness by second at "+originalStats.start+" s: "+windows+"\n"+
      "Average brightness "+Math.round(n)+"% → "+Math.round(avg(final,0))+"% · Near white "+bright.toFixed(1)+"% → "+avg(final,2).toFixed(1)+"%\n"+tips.join(" ");
  }
  async function post(stage,file,signal){
    const fd=new FormData();
    fd.append("video",file,"sample.mp4");fd.append("position",$("sampleAt").value);
    for(const {el} of fields)fd.append(el.name,el.type==="checkbox"?(el.checked?"on":"off"):el.value);
    for(const key of visualKeys){
      const el=$(key);
      if(el)fd.set(key,el.type==="checkbox"?(el.checked?"on":"off"):el.value);
    }
    fd.set("hflip",previewOrientation()?"on":"off");
    const r=await fetch("/editing/"+stage,{method:"POST",body:fd,signal});
    if(!r.ok)throw Error((await r.json().catch(()=>({}))).error||"Preview failed ("+r.status+").");
    return {blob:await r.blob(),stats:JSON.parse(r.headers.get("X-Studio-Stats"))};
  }
  async function render(){
    const id=++requestId;
    pending?.abort();pending=new AbortController();
    const signal=pending.signal;
    try{
      if(!sample){
        if(!current){$("videoInput").click();return}
        status("Preparing the selected scene…");
        const response=await post("sample",current,signal);
        if(id!==requestId)return;
        sample=response.blob;originalStats=response.stats;
        left.src=URL.createObjectURL(sample);
      }
      status("Rendering selected visual adjustments…");
      const result=await post("render",sample,signal);
      if(id!==requestId)return;
      const at=left.currentTime;
      pause();release(right);
      right.onloadedmetadata=()=>{
        if(id!==requestId)return;
        const t=Math.min(at,Math.max(0,right.duration-.1));
        right.currentTime=t;left.currentTime=t;
      };
      right.src=URL.createObjectURL(result.blob);
      $("previewBody").hidden=false;
      compareStats(result.stats);
      status("Drag to compare. Preview uses the export visual filters at reduced resolution. Batch mirrored variants also follow Mirrored Included.");
    }catch(e){if(id===requestId)status(e.message)}
  }
  $("sampleBtn").onclick=()=>{clearTimeout(timer);if(!current)status("Select a clip, then click Live preview.");render()};
  $("sampleAt").onchange=$("sampleFile").onchange=()=>{
    const reload=!!sample||!!pending;stop();current=selectedFiles[$("sampleFile").selectedIndex];
    if(reload&&current)render();
  };
  function pause(){left.pause();right.pause();$("playEdits").textContent="Play"}
  $("playEdits").onclick=async()=>{
    if(!left.paused){pause();return}
    if(left.ended||right.ended)left.currentTime=right.currentTime=0;
    try{await Promise.all([left.play(),right.play()]);$("playEdits").textContent="Pause"}
    catch{pause();status("Playback unavailable. Refresh the preview.")}
  };
  left.onended=right.onended=pause;
  left.ontimeupdate=()=>{
    if(!left.duration)return;
    $("seekEdits").value=left.currentTime/left.duration*1000;
    if(!left.paused&&Math.abs(right.currentTime-left.currentTime)>.1)right.currentTime=left.currentTime;
  };
  $("seekEdits").oninput=()=>{if(left.duration)left.currentTime=right.currentTime=left.duration*Number($("seekEdits").value)/1000};
  $("hearEdits").onclick=()=>{
    audio=audio==="Muted"?"Edited audio":audio==="Edited audio"?"Original audio":"Muted";
    left.muted=audio!=="Original audio";right.muted=audio!=="Edited audio";
    $("hearEdits").textContent=audio;
  };
  $("editing").ontoggle=()=>{if(!$("editing").open)pause()};
  $("liveWipe").querySelector("input").oninput=e=>$("liveWipe").style.setProperty("--split",e.target.value+"%");
  listPresets();changed(true);previewOrientation();
  return {queue,pause};
})();

function addQuality(container, quality) {
  if(!quality)return;
  const table=document.createElement("table");
  table.className="edit-metrics";
  const row=(values,tag="td")=>{
    const tr=table.insertRow();
    for(const text of values){
      const cell=document.createElement(tag);cell.textContent=text;tr.append(cell);
    }
  };
  row(["Quality dashboard","Original","Export"],"th");
  for(const [name,format] of [
    ["Resolution",m=>m.width+" × "+m.height],["Codec",m=>m.codec.toUpperCase()],
    ["Duration",m=>m.seconds+" s"],["File size",m=>m.mb+" MB"],
    ["Bitrate",m=>m.mbps+" Mbps"],["Audio",m=>m.audio.toUpperCase()]
  ])row([name,format(quality.source),format(quality.export)]);
  container.append(table);
}

function addImageWipe(container,before,after) {
  const panel=document.createElement("div");panel.className="wipe";
  panel.innerHTML='<img alt="Original frame" loading="lazy"><img alt="Exported frame" loading="lazy"><span>Original</span><span>Export</span><i></i><input aria-label="Compare exported frame" type="range" min="0" max="100" value="50">';
  panel.children[0].src=before;panel.children[1].src=after;
  panel.lastElementChild.oninput=e=>panel.style.setProperty("--split",e.target.value+"%");
  container.append(panel);
}

