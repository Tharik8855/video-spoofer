const delivery = (() => {
  const local = new Map(), latest = new Map();
  let active=null, busy=false, folder=null, token="", expires=0, client, clientId="";
  let googleReady, directoryId="", directoryName="";
  const note=text=>$("deliveryNote").textContent=text;
  const progress=$("deliveryProgress");
  const selected=()=>$("scopeZip").value==="latest"?latest:local;
  function showCount(){
    $("archiveCount").textContent=selected().size+" videos";
    $("getZip").disabled=busy||!selected().size;
    $("sendDrive").disabled=busy||!selected().size;
  }
  async function refresh(){
    try{
      const r=await fetch("/exports/available",{cache:"no-store"});
      if(!r.ok)throw Error("Refresh the page to unlock exports.");
      const list=await r.json();
      if(r.headers.get("X-Local-Studio")==="1")local.clear();
      for(const {url,name} of list)local.set(url,name);
      for(const url of latest.keys())if(!local.has(url))latest.delete(url);
      showCount();
    }catch(e){note("Could not refresh exports. "+e.message)}
  }
  function begin(){
    active=new Map();
    $("finishedZip").hidden=true;
    $("finishedZip").querySelectorAll("input").forEach(el=>el.remove());
  }
  function record(data){
    if(!active)return;
    active.set(data.download_url,data.filename);
    local.set(data.download_url,data.filename);showCount();
  }
  async function archive(items){
    note("Packing "+items.size+" videos…");
    const r=await fetch("/exports/zip",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({urls:[...items.keys()]})});
    if(!r.ok)throw Error((await r.json().catch(()=>({}))).error||"Could not create ZIP.");
    if(!r.headers.get("Content-Type")?.includes("application/zip"))throw Error("Unlock the studio first.");
    const stamp=new Date().toISOString().slice(0,19).replaceAll(":","-");
    return new File([await r.blob()],"Video-Studio-"+stamp+"-"+items.size+".zip",{type:"application/zip"});
  }
  function download(file){
    const link=document.createElement("a");
    link.href=URL.createObjectURL(file);link.download=file.name;
    document.body.append(link);link.click();link.remove();
    setTimeout(()=>URL.revokeObjectURL(link.href),120000);
  }
  function reset(){
    token="";expires=0;folder=null;directoryId="";directoryName="";
    $("autoDrive").checked=false;
    $("driveDestination").hidden=$("driveDisconnect").hidden=true;
    note("Disconnected from Video Studio.");
  }
  function connected(name){
    $("driveDestination").hidden=$("driveDisconnect").hidden=false;
    $("driveAccount").textContent=name;
    $("driveFolderLabel").hidden=!!folder;
    $("oauthSetup").hidden=true;
    note("Destination ready. Automatic delivery is off until you enable it.");
  }
  $("driveOrigin").textContent=location.origin;
  $("driveDisconnect").onclick=reset;
  $("syncFolder").hidden=!window.showDirectoryPicker;
  $("syncFolder").onclick=async()=>{
    try{
      const chosen=await window.showDirectoryPicker({mode:"readwrite"});
      reset();folder=chosen;connected("Local folder: "+folder.name+". Drive for desktop handles syncing.");
    }catch(e){if(e.name!=="AbortError")note("Folder access unavailable. Try Chrome or Edge.")}
  };
  $("driveConnect").onclick=()=>{
    $("oauthSetup").hidden=false;
    if(!googleReady){
      const script=document.createElement("script");
      script.src="https://accounts.google.com/gsi/client";
      $("signDrive").disabled=true;
      script.onload=()=>{$("signDrive").disabled=false};
      script.onerror=()=>{googleReady=false;note("Could not load Google sign-in.")};
      googleReady=true;document.head.append(script);
    }
    $("driveClient").focus();
  };
  $("signDrive").onclick=()=>{
    const id=$("driveClient").value.trim();
    if(!/^[a-zA-Z0-9_-]+\.apps\.googleusercontent\.com$/.test(id)){
      note("Enter a Google OAuth web client ID.");return;
    }
    if(!client||id!==clientId){
      clientId=id;
      client=google.accounts.oauth2.initTokenClient({
        client_id:id,scope:"https://www.googleapis.com/auth/drive.file",
        error_callback:()=>note("Google sign-in did not finish."),
        callback:r=>{
          if(!r.access_token){note("Google Drive permission was not granted.");return}
          reset();token=r.access_token;expires=Date.now()+Number(r.expires_in)*1000;
          connected("Google Drive · My Drive");
        }
      });
    }
    client.requestAccessToken({prompt:"select_account"});
  };
  async function googleCall(url,options={}){
    if(!token || Date.now()>expires-5000)throw Error("Reconnect Google Drive to continue.");
    const r=await fetch(url,{...options,headers:{...options.headers,Authorization:"Bearer "+token}});
    if(!r.ok&&r.status!==308){
      const err=await r.json().catch(()=>({}));
      throw Error(err.error?.message||"Google Drive error "+r.status);
    }
    return r;
  }
  const api="https://www.googleapis.com/drive/v3/files";
  async function destination(){
    const name=$("driveFolder").value.trim();
    if(!name)return "root";
    if(directoryId&&directoryName===name)return directoryId;
    const escaped=name.replaceAll("\\","\\\\").replaceAll("'","\\'");
    const mimeType="application/vnd.google-apps.folder";
    const query="trashed=false and 'root' in parents and mimeType='"+mimeType+"' and name='"+escaped+"'";
    const list=await (await googleCall(api+"?q="+encodeURIComponent(query)+"&fields=files(id)")).json();
    const found=list.files[0]||await (await googleCall(api,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name,mimeType})})).json();
    directoryName=name;directoryId=found.id;
    return found.id;
  }
  async function send(file){
    progress.hidden=false;progress.value=0;
    note("Saving "+file.name+"…");
    if(folder){
      let name=file.name;
      for(let i=2;;i++){
        try{await folder.getFileHandle(name)}
        catch(e){if(e.name==="NotFoundError")break;throw e}
        name=file.name.replace(/(\.[^.]+)$/,"_"+i+"$1");
      }
      const stream=await (await folder.getFileHandle(name,{create:true})).createWritable();
      try{
        for(let n=0;n<file.size;n+=8388608){
          await stream.write(file.slice(n,n+8388608));
          progress.value=100*Math.min(n+8388608,file.size)/file.size;
        }
        await stream.close();
      }catch(e){await stream.abort().catch(()=>{});throw e}
      return;
    }
    const parent=await destination();
    const init=await googleCall("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id,webViewLink,size",{
      method:"POST",headers:{"Content-Type":"application/json","X-Upload-Content-Type":file.type,"X-Upload-Content-Length":String(file.size)},
      body:JSON.stringify({name:file.name,parents:[parent]})});
    const uri=init.headers.get("Location");
    if(!uri||new URL(uri).origin!=="https://www.googleapis.com")throw Error("Could not start Drive transfer.");
    for(let n=0;n<file.size;){
      const end=Math.min(n+8388608,file.size);
      const r=await googleCall(uri,{method:"PUT",body:file.slice(n,end,file.type),
        headers:{"Content-Range":"bytes "+n+"-"+(end-1)+"/"+file.size}});
      if(r.status===308){
        const next=Number(r.headers.get("Range")?.split("-")[1])+1;
        if(!(next>n&&next<=end))throw Error("Drive did not confirm this chunk.");
        n=next;progress.value=n*100/file.size;continue;
      }
      const saved=await r.json();
      if(Number(saved.size)!==file.size)throw Error("Drive size verification failed.");
      const a=document.createElement("a");a.href=saved.webViewLink;a.target="_blank";a.rel="noopener";a.textContent=file.name;
      $("deliveryLinks").append(a);return;
    }
    throw Error("Drive did not confirm completion.");
  }
  async function deliver(items,save,upload){
    if(!items.size||busy||(!save&&!upload))return;
    busy=true;showCount();
    const settings=[...$("deliveryBox").querySelectorAll("button,input,select")];
    const enabled=settings.filter(el=>!el.disabled);enabled.forEach(el=>el.disabled=true);
    try{
      const zip=upload&&$("driveAsZip").checked;
      const bundle=(save||zip)?await archive(items):null;
      if(save)download(bundle);
      if(upload){
        if(zip)await send(bundle);
        else for(const [url,name] of items){
          const r=await fetch(url);
          if(!r.ok||!r.headers.get("Content-Type")?.startsWith("video/"))throw Error("Export unavailable. Refresh the list.");
          const data=await r.blob();await send(new File([data],name,{type:data.type}));
        }
      }
      note(items.size+" videos · "+[save?"ZIP download started":"",upload?(folder?"Saved in "+folder.name:"Uploaded to Google Drive"):""].filter(Boolean).join(" · "));
    }catch(e){note(e.message+" Your original exports are unchanged.")}
    finally{busy=false;progress.hidden=true;enabled.forEach(el=>el.disabled=false);showCount()}
  }
  async function finish(){
    if(!active)return;
    const items=active;active=null;
    if(!items.size)return;
    latest.clear();for(const [url,name] of items)latest.set(url,name);
    $("scopeZip").value="latest";showCount();
    const form=$("finishedZip");
    for(const url of items.keys()){
      const field=document.createElement("input");
      field.type="hidden";field.name="urls";field.value=url;
      form.append(field);
    }
    $("finishedNote").textContent=items.size+" finished video"+(items.size===1?"":"s")+" · This run only";
    form.hidden=false;
    if($("autoDrive").checked)await deliver(items,false,true);
  }
  $("finishedZip").onsubmit=()=>{
    $("finishedNote").textContent="Requesting ZIP for "+$("finishedZip").querySelectorAll("input").length+" finished clips. Check your browser downloads.";
    $("downloadFinished").disabled=true;
    setTimeout(()=>$("downloadFinished").disabled=false,2000);
  };
  $("zipResponse").onload=()=>{
    const doc=$("zipResponse").contentDocument;
    if(!doc || doc.URL==="about:blank")return;
    try{$("finishedNote").textContent=JSON.parse(doc.body.textContent).error}
    catch{$("finishedNote").textContent="Download failed. Check that Studio is running and unlocked."}
  };
  $("refreshZip").onclick=refresh;
  $("scopeZip").onchange=showCount;
  $("getZip").onclick=()=>deliver(new Map(selected()),true,false);
  $("sendDrive").onclick=()=>deliver(new Map(selected()),false,true);
  showCount();refresh();
  return {begin,record,finish,isBusy:()=>busy};
})();
