package ru.photocloud.share;

import android.app.Activity;
import android.app.Dialog;
import android.content.DialogInterface;
import android.view.*;
import android.widget.*;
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
        return "master".equals(branch) ? "master · стабильная" : "beta".equals(branch) ? "beta · тестовая" : branch;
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
    private enum Label { TITLE, SECTION, VERSION }

    private static void label(LinearLayout body,String text,Label kind){
        android.content.Context context=body.getContext();
        int pad=Math.round(16*context.getResources().getDisplayMetrics().density);
        TextView row=new TextView(context);
        row.setText(text);
        row.setPadding(pad,0,pad,0);
        LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-1,-2);
        if(kind==Label.VERSION){
            row.setTextSize(14);
            row.setTextColor(context.getColor(R.color.pc_muted));
            lp.bottomMargin=pad;
        }else{
            boolean title=kind==Label.TITLE;
            row.setTextSize(title?26:16);
            row.setTextColor(context.getColor(title?R.color.pc_ink:R.color.pc_accent));
            row.setTypeface(android.graphics.Typeface.create("sans-serif-medium",0));
            row.setAccessibilityHeading(true);
            lp.topMargin=title?pad/2:pad;
            lp.bottomMargin=pad/2;
        }
        body.addView(row,lp);
    }

    private static void setting(LinearLayout body,String text,View.OnClickListener action){
        android.content.Context context=body.getContext();
        int pad=Math.round(16*context.getResources().getDisplayMetrics().density);
        Button row=new Button(context);
        row.setText(text);
        row.setAllCaps(false);
        row.setTextSize(16);
        row.setTextColor(context.getColor(R.color.pc_ink));
        row.setPadding(pad,pad/2,pad,pad/2);
        row.setGravity(Gravity.START|Gravity.CENTER_VERTICAL);
        row.setMinHeight(pad*3);
        row.setBackgroundTintList(null);
        row.setBackgroundResource(R.drawable.pc_secondary);
        row.setOnClickListener(action);
        LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-1,-2);
        lp.bottomMargin=pad/2;
        body.addView(row,lp);
    }
    static void settings(Activity a) {
        Dialog screen=new Dialog(a,R.style.PhotoCloud);
        ScrollView scroll=new ScrollView(a);
        scroll.setOnApplyWindowInsetsListener((view,insets)->{
            view.setPadding(insets.getSystemWindowInsetLeft(),insets.getSystemWindowInsetTop(),
                insets.getSystemWindowInsetRight(),insets.getSystemWindowInsetBottom());
            return insets;
        });
        LinearLayout body=new LinearLayout(a);
        body.setOrientation(LinearLayout.VERTICAL);
        int pad=Math.round(16*a.getResources().getDisplayMetrics().density);
        body.setPadding(pad,pad,pad,pad);
        scroll.addView(body);
        String version="—";
        try { version=a.getPackageManager().getPackageInfo(a.getPackageName(),0).versionName; }
        catch(android.content.pm.PackageManager.NameNotFoundException ignored){}
        label(body,"Настройки",Label.TITLE);
        label(body,"Синхронизация",Label.SECTION);
        setting(body,"Папки и синхронизация",v->{
            screen.dismiss();
            a.startActivityForResult(new Intent(a,SyncActivity.class),3);
        });
        setting(body,"Исключённые файлы",v->{
            screen.dismiss();
            a.startActivityForResult(new Intent(a,SyncActivity.class).putExtra("excluded",true),3);
        });
        label(body,"Обновления",Label.SECTION);
        setting(body,"Канал · "+label(selected(a)),v->{screen.dismiss();choose(a);});
        setting(body,"Проверить обновления",v->{screen.dismiss();check(a,true);});
        label(body,"О приложении",Label.SECTION);
        label(body,"Версия "+version,Label.VERSION);
        setting(body,"Разрешения Android",v->{
            try {a.startActivity(new Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                android.net.Uri.parse("package:"+a.getPackageName())));}
            catch(android.content.ActivityNotFoundException e){toast(a,"Откройте настройки приложения в Android");}
        });
        setting(body,"Конфиденциальность",v->new PhotoDialog(a).setTitle("Доступ к файлам")
            .setMessage("Приложение читает доступные фото и видео в выбранных папках. Для сверки оно использует хеши файлов. Загрузка начинается после подтверждения. Статусы сохраняются на телефоне после выхода из аккаунта.")
            .setPositiveButton("Закрыть",null).show());
        setting(body,"PhotoCloud на GitHub",v->{
            try {a.startActivity(new Intent(Intent.ACTION_VIEW,android.net.Uri.parse("https://github.com/ilya12077/photocloud")));}
            catch(android.content.ActivityNotFoundException e){toast(a,"Не удалось открыть браузер");}
        });
        setting(body,"Назад",v->screen.dismiss());
        screen.setContentView(scroll);
        screen.show();
        screen.getWindow().setLayout(-1,-1);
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
                    new PhotoDialog(a).setTitle("Канал обновлений")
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
                long newest=0, apkSize=0;
                String notes="";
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
                                {
                                    long candidate=Long.parseLong(tag.substring(prefix.length()));
                                    if(candidate>newest){
                                        newest=candidate;
                                        apkSize=asset.optLong("size",0);
                                        notes=r.optString("body","").trim();
                                    }
                                }
                        }
                    }
                    if(list.length()<50) break;
                }
                final long version=newest;
                final String sizeLabel=apkSize>0?String.format(Locale.getDefault()," · %.1f МБ",apkSize/1e6):"";
                final String changes=notes.isEmpty()?"":"\n\n"+(notes.length()>240?notes.substring(0,240)+"…":notes);
                a.runOnUiThread(()->{
                    if(a.isDestroyed() || a.isFinishing() || !branch.equals(selected(a))) return;
                    if(version<=installed){
                        if(manual) toast(a,version==0?"Сборка пока недоступна":
                                label(branch)+" · установлена "+installed+", в канале "+version+". Ждём более новую сборку.");
                        return;
                    }
                    new PhotoDialog(a).stackActions().setTitle("Доступно обновление")
                        .setMessage("Сборка "+installed+" → "+version+sizeLabel+"\nКанал: "+label(branch)+changes+"\n\nСкачать и установить обновление?")
                        .setNegativeButton("Позже",null)
                        .setPositiveButton("Скачать",(dialog,i)->{
                            if(branch.equals(selected(a))) a.startActivity(new Intent(a,UpdateActivity.class)
                                .putExtra("branch",branch).putExtra("version",version));
                        }).show();
                });
            } catch(Exception e){if(manual) a.runOnUiThread(()->toast(a,"Не удалось проверить обновления"));}
        },"PhotoCloudUpdates").start();
    }
}

/** Shared in-app dialog. Platform permission and installer prompts stay system-owned. */
final class PhotoDialog {
    private final Activity host;
    private final Dialog dialog;
    private final LinearLayout body, actions;
    private final TextView title;
    private Button positive;
    private int dp(int value) { return Math.round(value*host.getResources().getDisplayMetrics().density); }
    private int color(int id) { return host.getColor(id); }

    PhotoDialog(Activity activity) { this(activity,true); }
    PhotoDialog(Activity activity, boolean showMark) {
        host = activity;
        dialog = new Dialog(host,R.style.PhotoDialog);
        dialog.requestWindowFeature(Window.FEATURE_NO_TITLE);
        dialog.setCanceledOnTouchOutside(true);
        Window window = dialog.getWindow();
        window.setBackgroundDrawable(new android.graphics.drawable.ColorDrawable(android.graphics.Color.TRANSPARENT));
        window.setDimAmount(.58f);
        window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
        LinearLayout card = new LinearLayout(host);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackgroundResource(R.drawable.pc_dialog);
        card.setPadding(dp(16),dp(16),dp(16),dp(16));
        card.setMinimumWidth(Math.min(dp(520),host.getResources().getDisplayMetrics().widthPixels-dp(24)));
        LinearLayout heading = new LinearLayout(host);
        heading.setGravity(Gravity.CENTER_VERTICAL);
        ImageView mark = new ImageView(host);
        mark.setImageResource(R.drawable.pc_logo);
        if(showMark)heading.addView(mark,dp(38),dp(38));
        title = new TextView(host);
        title.setTextSize(20);
        title.setTextColor(color(R.color.pc_ink));
        title.setTypeface(android.graphics.Typeface.create("sans-serif-medium",0));
        title.setPadding(showMark?dp(10):dp(4),0,0,0);
        heading.addView(title,new LinearLayout.LayoutParams(0,-2,1));
        card.addView(heading);
        ScrollView scroll = new ScrollView(host);
        body = new LinearLayout(host);
        body.setOrientation(LinearLayout.VERTICAL);
        body.setPadding(0,dp(12),0,dp(4));
        scroll.addView(body,-1,-2);
        card.addView(scroll,new LinearLayout.LayoutParams(-1,-2,1));
        actions = new LinearLayout(host);
        actions.setBaselineAligned(false);
        actions.setGravity(Gravity.CENTER_VERTICAL);
        actions.setPadding(0,dp(12),0,0);
        actions.setVisibility(View.GONE);
        card.addView(actions,new LinearLayout.LayoutParams(-1,-2));
        dialog.setContentView(card);
    }
    PhotoDialog setTitle(String value) {
        title.setText(value);
        dialog.setTitle(value);
        return this;
    }
    PhotoDialog setMessage(String value) {
        TextView message = new TextView(host);
        message.setText(value);
        message.setTextSize(16);
        message.setLineSpacing(dp(3),1f);
        message.setTextColor(color(R.color.pc_ink));
        message.setPadding(dp(2),dp(3),dp(2),dp(6));
        body.addView(message);
        return this;
    }
    PhotoDialog setView(View view) {
        if(view instanceof ScrollView) {
            ScrollView old=(ScrollView)view;
            view=old.getChildAt(0);
            old.removeView(view);
        }
        body.addView(view,new LinearLayout.LayoutParams(-1,-2));
        return this;
    }
    private Button button(String text,boolean primary) {
        Button b = new Button(host);
        b.setAllCaps(false);
        b.setSingleLine(false);b.setHorizontallyScrolling(false);
        b.setText(text);
        b.setTextSize(15);
        b.setTypeface(android.graphics.Typeface.create("sans-serif-medium",0));
        b.setTextColor(color(primary?R.color.pc_on_accent:R.color.pc_ink));
        b.setBackgroundTintList(null);
        b.setBackgroundResource(primary?R.drawable.pc_primary:R.drawable.pc_secondary);
        b.setStateListAnimator(null);
        b.setMinWidth(0);
        b.setMinHeight(dp(48));
        b.setPadding(dp(10),dp(10),dp(10),dp(10));
        return b;
    }
    PhotoDialog stackActions() {
        actions.setOrientation(LinearLayout.VERTICAL);
        return this;
    }
    private void action(String value,int which,DialogInterface.OnClickListener listener) {
        boolean main = which==DialogInterface.BUTTON_POSITIVE;
        Button b=button(value,main);
        b.setGravity(Gravity.CENTER);
        b.setMinHeight(dp(48));
        b.setOnClickListener(v->{
            dialog.dismiss();
            if(listener!=null)listener.onClick(dialog,which);
        });
        if(main)positive=b;
        actions.setVisibility(View.VISIBLE);
        if (actions.getOrientation() == LinearLayout.VERTICAL) {
            LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            if (!main) params.topMargin = dp(8);
            actions.addView(b, main ? 0 : actions.getChildCount(), params);
            return;
        }
        if(actions.getChildCount()>0)actions.addView(new View(host),main?actions.getChildCount():0,new LinearLayout.LayoutParams(dp(8),0));
        actions.addView(b,main?actions.getChildCount():0,new LinearLayout.LayoutParams(0,ViewGroup.LayoutParams.WRAP_CONTENT,1));
    }
    PhotoDialog setPositiveButton(String label,DialogInterface.OnClickListener l){
        action(label,DialogInterface.BUTTON_POSITIVE,l);return this;
    }
    PhotoDialog setNegativeButton(String label,DialogInterface.OnClickListener l){
        action(label,DialogInterface.BUTTON_NEGATIVE,l);return this;
    }
    PhotoDialog setItems(String[] labels,DialogInterface.OnClickListener l){
        return setSingleChoiceItems(labels,-1,l);
    }
    PhotoDialog setSingleChoiceItems(String[] labels,int checked,DialogInterface.OnClickListener l){
        for(int index=0;index<labels.length;index++){
            final int item=index;
            Button row=button(labels[index],false);
            row.setGravity(Gravity.START|Gravity.CENTER_VERTICAL);
            row.setPadding(dp(14),dp(13),dp(14),dp(13));
            if(index==checked){
                row.setText("✓  "+labels[index]);
                row.setTextColor(color(R.color.pc_accent));
            }
            row.setOnClickListener(v->{dialog.dismiss();l.onClick(dialog,item);});
            LinearLayout.LayoutParams params=new LinearLayout.LayoutParams(-1,-2);
            params.topMargin=dp(8);
            body.addView(row,params);
        }
        return this;
    }
    PhotoDialog setOnCancelListener(DialogInterface.OnCancelListener l){dialog.setOnCancelListener(l);return this;}
    void setOnDismissListener(DialogInterface.OnDismissListener l){dialog.setOnDismissListener(l);}
    Button positiveButton(){return positive;}
    PhotoDialog show(){
        if(host.isFinishing()||host.isDestroyed())return this;
        dialog.show();
        int width=Math.min(dp(520),host.getResources().getDisplayMetrics().widthPixels-dp(24));
        dialog.getWindow().setLayout(width,WindowManager.LayoutParams.WRAP_CONTENT);
        return this;
    }
}
