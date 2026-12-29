use mlua::{Lua, LuaSerdeExt, Table};
use std::path::Path;
fn vm(candidate: bool)->Lua {
    let directory=std::env::var(if candidate {"NEON_TELEGRAM_CANDIDATE"}else{"NEON_TELEGRAM_BASE"}).expect("offline test source directory");
    let file=Path::new(&directory).join("main.lua");
    let lua=Lua::new();
    lua.load(r#"
        __calls={} __store={} __timers={} __clock=1000000 __asks=0 __writes=0 __statuses={}
        jarvis={settings={bot_token='TEST_TOKEN',allowed_users='мама=111, папа=222, брат=333',receive_updates=false},info={assistant='Test'},json={}}
        jarvis.norm=function(s) return tostring(s):lower() end
        jarvis.normalize=jarvis.norm
        jarvis.now=function() return __clock end
        jarvis.random=function(a,b) return a end
        jarvis.urlencode=function(s) return tostring(s) end
        jarvis.log=function() end
        jarvis.status=function(s) table.insert(__statuses,s) end
        jarvis.store={get=function(k) return __store[k] end,set=function(k,v) __store[k]=v __writes=__writes+1 end}
        jarvis.timers={after=function(ms,fn) table.insert(__timers,{ms=ms,fn=fn}) return #__timers end,cancel=function(i) __timers[i]=false end}
        jarvis.ask=function(text,opts) __asks=__asks+1 return {ok=true,answer='reply:'..text} end
        jarvis.transcribe=function() return {ok=true,text='voice-note'} end
        jarvis.fetch=function(url,opts)
          local body=opts and opts.body and jarvis.json.decode(opts.body) or nil
          table.insert(__calls,{url=url,body=body})
          if url:find('getFile',1,true) then return {ok=true,status=200,body='{"ok":true,"result":{"file_path":"voice.ogg"}}'} end
          if opts and opts.response_encoding=='base64' then return {ok=true,status=200,body_base64='AA=='} end
          return {ok=true,status=200,body='{"ok":true,"result":{"message_id":1}}'}
        end
    "#).exec().unwrap();
    let api:Table=lua.globals().get("jarvis").unwrap();let json:Table=api.get("json").unwrap();
    json.set("encode",lua.create_function(|lua,value:mlua::Value|{let v:serde_json::Value=lua.from_value(value)?;serde_json::to_string(&v).map_err(mlua::Error::external)}).unwrap()).unwrap();
    json.set("decode",lua.create_function(|lua,value:String|{let v:serde_json::Value=serde_json::from_str(&value).map_err(mlua::Error::external)?;lua.to_value(&v)}).unwrap()).unwrap();
    let mut source=std::fs::read_to_string(file).unwrap();
    let point=source.rfind("\nreturn {\n").expect("module exports");
    source.insert_str(point,"\n__process=process_message\n__resolve=resolve_chat_id\n__meta=tg_api_meta\n__call=tg_call\n__add=add_reminder\n__cancel=cancel_reminder\n__restore=restore_reminders\n");
    let exports:Table=lua.load(&source).eval().unwrap();lua.globals().set("exports",exports).unwrap();lua
}
fn exec(lua:&Lua,code:&str){lua.load(code).exec().unwrap()}
#[test] fn baseline_proves_non_private_messages_were_accepted(){let lua=vm(false);exec(&lua,"__process('TEST_TOKEN',{chat={id=-99,type='group'},from={id=111},text='hello'}); assert(__asks==1 and __writes>0)");}
#[test] fn candidate_ignores_all_non_private_and_unauthorized_messages(){
 let lua=vm(true);exec(&lua,r#"
 for _,kind in ipairs({'group','supergroup','channel','unknown'}) do
   __process('TEST_TOKEN',{chat={id=-99,type=kind},from={id=111},text='/whoami',voice={file_id='v'},photo={{file_id='p'}}})
 end
 __process('TEST_TOKEN',{chat={id=444,type='private'},from={id=444},text='hello'})
 __process('TEST_TOKEN',{chat={id=111,type='private'},from={id=444},text='hello'})
 __process('TEST_TOKEN',{chat={id=111},from={id=111},text='hello'})
 assert(__asks==0 and __writes==0 and #__calls==0)
 "#);
}
#[test] fn replies_and_voice_stay_bound_to_three_private_chats(){let lua=vm(true);exec(&lua,r#"
 for _,id in ipairs({111,222,333}) do __process('TEST_TOKEN',{chat={id=id,type='private'},from={id=id},text='hello'}) end
 assert(__asks==3 and __store.last_chat_id=='333')
 local targets={} for _,call in ipairs(__calls) do if call.url:find('sendMessage',1,true) then targets[#targets+1]=tostring(call.body.chat_id) end end
 assert(#targets==3 and targets[1]=='111' and targets[2]=='222' and targets[3]=='333')
 __process('TEST_TOKEN',{chat={id=111,type='private'},from={id=111},voice={file_id='v'}})
 assert(__asks==4 and __store.last_chat_id=='111')
 assert(tostring(__calls[#__calls].body.chat_id)=='111')
 "#);}
#[test] fn old_group_jobs_and_disallowed_targets_never_reach_fetch(){let lua=vm(true);exec(&lua,r#"
 local value,err=__meta('TEST_TOKEN','sendMessage',{chat_id='-99',text='old group job'}) assert(value==nil and err~=nil)
 value,err=__call('TEST_TOKEN','sendPhoto',{chat_id='444',photo='fake'}) assert(value==nil and err~=nil)
 value,err=__call('TEST_TOKEN','sendMessage',{chat_id='222',text='allowed'}) assert(value~=nil)
 assert(#__calls==1 and tostring(__calls[1].body.chat_id)=='222')
 "#);}
#[test] fn reminder_retains_origin_and_cannot_be_cancelled_from_another_chat(){let lua=vm(true);exec(&lua,r#"
 local a=__add('111','first',1) local b=__add('333','third',2)
 assert(a.chat_id=='111' and b.chat_id=='333')
 local removed,err=__cancel(a.id,'333') assert(removed==false and err~=nil)
 __store.last_chat_id='222' __clock=__clock+3000
 local callbacks=__timers __timers={} for _,timer in pairs(callbacks) do if timer then timer.fn() end end
 local targets={} for _,call in ipairs(__calls) do if call.url:find('sendMessage',1,true) then targets[tostring(call.body.chat_id)]=true end end
 assert(targets['111'] and targets['333'] and not targets['222'])
 "#);}
#[test] fn multiple_users_require_explicit_destination_and_receive_updates_flag_survives(){let lua=vm(true);exec(&lua,r#"
 __store.last_chat_id='333' local id,err=__resolve(nil) assert(id==nil and err~=nil)
 id,err=__resolve('222') assert(id=='222' and err==nil)
 id,err=__resolve('444') assert(id==nil and err~=nil)
 exports.init() for _,call in ipairs(__calls) do assert(not call.url:find('getUpdates',1,true)) end
 "#);}
