package ru.photocloud.share;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.widget.Toast;
import java.io.*;
import java.net.*;
import java.util.*;
import org.json.*;

final class Channels {
    private static String selected(Activity a) {
        return a.getSharedPreferences("updates",0).getString("branch","master");
    }
    static String prefix(String branch) {
        if ("master".equals(branch)) return "android-v";
        if ("beta".equals(branch)) return "android-beta-v";
        throw new IllegalArgumentException();
    }
    private static String label(String branch) {
        return "master".equals(branch) ? "master · стабильная" : branch;
    }
    private static JSONArray github(String path) throws Exception {
        HttpURLConnection c=(HttpURLConnection)new URL("https://api.github.com/repos/ilya12077/photocloud/"+path).openConnection();
        c.setConnectTimeout(8000);
        c.setReadTimeout(12000);
        c.setInstanceFollowRedirects(false);
        c.setRequestProperty("User-Agent","PhotoCloud-Android");
        try {
            if(c.getResponseCode()!=200) throw new IOException();
            try(InputStream in=c.getInputStream()){
                ByteArrayOutputStream data=new ByteArrayOutputStream();
                byte[] buf=new byte[8192];
                int n;
                while((n=in.read(buf))!=-1) {
                    if(data.size()+n>4194304) throw new IOException();
                    data.write(buf,0,n);
                }
                return new JSONArray(data.toString("UTF-8"));
            }
        } finally { c.disconnect(); }
    }

    private static void toast(Activity a,String msg) {
        if(!a.isDestroyed() && !a.isFinishing()) Toast.makeText(a,msg,Toast.LENGTH_LONG).show();
    }
    static void settings(Activity a) {
        new AlertDialog.Builder(a).setTitle("Настройки приложения")
            .setItems(new String[]{"Папки и синхронизация","Канал обновлений · "+label(selected(a)),
                "Проверить обновления"},(dialog,i)->{
                if(i==0) a.startActivityForResult(new Intent(a,SyncActivity.class),3);
                if(i==1) choose(a);
                if(i==2) check(a,true);
            }).show();
    }
    private static void choose(Activity a) {
        toast(a,"Получаем ветки с GitHub…");
        new Thread(()->{
            try {
                JSONArray list=github("branches?per_page=100");
                List<String> names=new ArrayList<>(),labels=new ArrayList<>();
                for(int i=0;i<list.length();i++) {
                    String name=list.getJSONObject(i).getString("name");
                    boolean available=name.equals("master") || name.equals("beta");
                    names.add(name);
                    labels.add(label(name)+(available?"":" · без APK"));
                }
                a.runOnUiThread(()->{
                    if(a.isFinishing() || a.isDestroyed()) return;
                    new AlertDialog.Builder(a).setTitle("Канал обновлений")
                        .setSingleChoiceItems(labels.toArray(new String[0]),names.indexOf(selected(a)),(dialog,i)->{
                            String name=names.get(i);
                            dialog.dismiss();
                            if(!name.equals("master") && !name.equals("beta")) {
                                toast(a,"Для этой ветки нет подписанных сборок"); return;
                            }
                            a.getSharedPreferences("updates",0).edit().putString("branch",name).apply();
                            check(a,true);
                        }).show();
                });
            } catch(Exception e){a.runOnUiThread(()->toast(a,"Не удалось получить ветки GitHub"));}
        },"PhotoCloudBranches").start();
    }

    static void check(Activity a,boolean manual) {
        String branch=selected(a);
        if(manual) toast(a,"Проверяем обновления…");
        new Thread(()->{
            try {
                long installed=a.getPackageManager().getPackageInfo(a.getPackageName(),0).getLongVersionCode();
                String prefix=prefix(branch);
                long newest=0;
                for(int page=1; page<=5 && newest==0; page++){
                    JSONArray list=github("releases?per_page=50&page="+page);
                    for(int i=0;i<list.length();i++) {
                        JSONObject r=list.getJSONObject(i);
                        String tag=r.optString("tag_name");
                        if(r.optBoolean("draft") || r.optBoolean("prerelease")!=branch.equals("beta")
                                || !tag.matches(prefix+"[1-9][0-9]{0,9}")) continue;
                        JSONArray assets=r.getJSONArray("assets");
                        for(int j=0;j<assets.length();j++) {
                            JSONObject asset=assets.getJSONObject(j);
                            if("PhotoCloud.apk".equals(asset.optString("name")) && "uploaded".equals(asset.optString("state")))
                                newest=Math.max(newest,Long.parseLong(tag.substring(prefix.length())));
                        }
                    }
                    if(list.length()<50) break;
                }
                final long version=newest;
                a.runOnUiThread(()->{
                    if(a.isDestroyed() || a.isFinishing() || !branch.equals(selected(a))) return;
                    if(version<=installed){
                        if(manual) toast(a,version==0?"Сборка пока недоступна":
                                label(branch)+" · установлена "+installed+", в канале "+version+". Ждём более новую сборку.");
                        return;
                    }
                    new AlertDialog.Builder(a).setTitle("Обновление PhotoCloud")
                        .setMessage(label(branch)+" · сборка "+version+". Скачать и установить?")
                        .setNegativeButton("Позже",null)
                        .setPositiveButton("Обновить",(dialog,i)->{
                            if(branch.equals(selected(a))) a.startActivity(new Intent(a,UpdateActivity.class)
                                .putExtra("branch",branch).putExtra("version",version));
                        }).show();
                });
            } catch(Exception e){if(manual) a.runOnUiThread(()->toast(a,"Не удалось проверить обновления"));}
        },"PhotoCloudUpdates").start();
    }
}
