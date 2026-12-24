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
    private static int dp(View v,int size){
        return Math.round(size*v.getResources().getDisplayMetrics().density);
    }

    private static LinearLayout section(LinearLayout body,String title){
        android.content.Context context=body.getContext();
        TextView heading=new TextView(context);
        heading.setText(title);
        heading.setTextSize(15);
        heading.setTextColor(context.getColor(R.color.pc_accent));
        heading.setTypeface(android.graphics.Typeface.create("sans-serif-medium",0));
        heading.setAccessibilityHeading(true);
        heading.setPadding(dp(body,16),dp(body,20),dp(body,16),dp(body,8));
        body.addView(heading);

        LinearLayout group=new LinearLayout(context);
        group.setOrientation(LinearLayout.VERTICAL);
        group.setBackgroundResource(R.drawable.pc_card);
        group.setClipToOutline(true);
        body.addView(group,-1,-2);
        return group;
    }

    private static void setting(LinearLayout group,int icon,String text,View.OnClickListener action){
        android.content.Context context=group.getContext();
        int pad=dp(group,16);
        if(group.getChildCount()>0){
            View line=new View(context);
            line.setBackgroundResource(R.color.pc_line);
            LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(-1,dp(group,1));
            lp.setMarginStart(dp(group,50));
            lp.setMarginEnd(pad);
            group.addView(line,lp);
        }
        Button row=new Button(context);
        row.setAllCaps(false);
        row.setSingleLine(false);
        row.setTextSize(16);
        row.setTextColor(context.getColor(R.color.pc_ink));
        int split=text.indexOf('\n');
        if(split>=0){
            android.text.SpannableString value=new android.text.SpannableString(text);
            int flags=android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE;
            value.setSpan(new android.text.style.ForegroundColorSpan(context.getColor(R.color.pc_muted)),split+1,text.length(),flags);
            value.setSpan(new android.text.style.RelativeSizeSpan(0.875f),split+1,text.length(),flags);
            row.setText(value);
        }else row.setText(text);
        row.setBackgroundTintList(null);
        row.setBackgroundResource(R.drawable.pc_setting_press);
        row.setCompoundDrawablesRelativeWithIntrinsicBounds(icon,0,0,0);
        row.setCompoundDrawablePadding(dp(group,12));
        row.setCompoundDrawableTintList(context.getColorStateList(R.color.pc_muted));
        row.setPadding(pad,dp(group,12),pad,dp(group,12));
        row.setGravity(Gravity.START|Gravity.CENTER_VERTICAL);
        row.setMinHeight(dp(group,56));
        row.setOnClickListener(action);
        group.addView(row,-1,-2);
    }

    enum Tab { HOME, ALBUMS, SYNC, SETTINGS }

    private static void tab(LinearLayout bar,Tab tab,String text,int icon,Tab current,
                            java.util.function.Consumer<Tab> navigate){
        Button b=new Button(bar.getContext());
        b.setBackgroundTintList(null);
        b.setBackgroundResource(R.drawable.pc_setting_press);
        b.setAllCaps(false);
        b.setSingleLine(false);
        b.setTextSize(11);
        b.setText(text);
        b.setGravity(Gravity.CENTER);
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setMinHeight(dp(bar,56));
        b.setPadding(dp(bar,2),dp(bar,7),dp(bar,2),dp(bar,7));
        b.setSelected(current==tab);
        int color=current==tab?R.color.pc_accent:R.color.pc_ink;
        b.setTextColor(bar.getContext().getColor(color));
        b.setCompoundDrawablesRelativeWithIntrinsicBounds(0,icon,0,0);
        b.setCompoundDrawablePadding(dp(bar,4));
        b.setCompoundDrawableTintList(bar.getContext().getColorStateList(color));
        if(current!=tab)b.setOnClickListener(v->navigate.accept(tab));
        else b.setClickable(false);
        bar.addView(b,new LinearLayout.LayoutParams(0,-1,tab==Tab.SYNC?1.55f:tab==Tab.SETTINGS?1.2f:1f));
    }

    static View withNavigation(Activity a,View content,Tab current,boolean canSync,
                               java.util.function.Consumer<Tab> navigate){
        LinearLayout root=new LinearLayout(a);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundResource(R.color.pc_canvas);
        root.addView(content,new LinearLayout.LayoutParams(-1,0,1));
        View line=new View(a);
        line.setBackgroundResource(R.color.pc_line);
        root.addView(line,-1,dp(root,1));
        LinearLayout bar=new LinearLayout(a);
        bar.setBaselineAligned(false);
        bar.setBackgroundResource(R.color.pc_surface);
        tab(bar,Tab.HOME,"Галерея",R.drawable.pc_nav_home,current,navigate);
        tab(bar,Tab.ALBUMS,"Альбомы",R.drawable.pc_nav_albums,current,navigate);
        if(canSync)tab(bar,Tab.SYNC,"Синхронизация",R.drawable.pc_nav_sync,current,navigate);
        tab(bar,Tab.SETTINGS,"Настройки",R.drawable.pc_nav_settings,current,navigate);
        root.addView(bar,-1,-2);
        root.setOnApplyWindowInsetsListener((v,i)->{
            v.setPadding(i.getSystemWindowInsetLeft(),i.getSystemWindowInsetTop(),i.getSystemWindowInsetRight(),0);
            bar.setPadding(0,0,0,i.getSystemWindowInsetBottom());
            return i;
        });
        return root;
    }

    static void animateTab(Activity a){
        a.overridePendingTransition(R.anim.pc_tab_enter,R.anim.pc_tab_exit);
    }
    static void openSync(Activity a,boolean excluded){
        if(a instanceof SyncActivity){
            if(excluded)((SyncActivity)a).showExclusions();
            return;
        }
        a.startActivityForResult(new Intent(a,SyncActivity.class)
            .addFlags(Intent.FLAG_ACTIVITY_REORDER_TO_FRONT).putExtra("excluded",excluded),3);
        animateTab(a);
    }

    static void settings(Activity a,boolean canSync) {
        Dialog screen=new Dialog(a,R.style.PhotoCloud);
        ScrollView scroll=new ScrollView(a);
        LinearLayout body=new LinearLayout(a);
        body.setOrientation(LinearLayout.VERTICAL);
        int pad=Math.round(16*a.getResources().getDisplayMetrics().density);
        body.setPadding(pad,pad,pad,pad);
        scroll.addView(body);
        String version="—";
        try { version=a.getPackageManager().getPackageInfo(a.getPackageName(),0).versionName; }
        catch(android.content.pm.PackageManager.NameNotFoundException ignored){}
        LinearLayout header=new LinearLayout(a);
        header.setGravity(Gravity.CENTER_VERTICAL);
        ImageButton back=new ImageButton(a);
        back.setImageResource(R.drawable.pc_back);
        back.setContentDescription("Назад");
        back.setBackgroundResource(R.drawable.pc_setting_press);
        back.setOnClickListener(v->screen.dismiss());
        header.addView(back,dp(body,48),dp(body,48));
        TextView title=new TextView(a);
        title.setText("Настройки");
        title.setTextSize(26);
        title.setAccessibilityHeading(true);
        title.setTextColor(a.getColor(R.color.pc_ink));
        title.setPadding(pad/2,0,0,0);
        header.addView(title);
        body.addView(header,-1,-2);

        if(canSync){
            LinearLayout sync=section(body,"Синхронизация");
            setting(sync,R.drawable.pc_folder,"Папки и синхронизация",v->{
                screen.dismiss();
                openSync(a,false);
            });
            setting(sync,R.drawable.pc_remove,"Исключённые файлы",v->{
                screen.dismiss();
                openSync(a,true);
            });
        }
        LinearLayout group=section(body,"Обновления");
        setting(group,R.drawable.pc_branch,"Канал обновлений\n"+label(selected(a)),v->{screen.dismiss();choose(a);});
        setting(group,R.drawable.pc_refresh,"Проверить обновления",v->{screen.dismiss();check(a,true);});
        group=section(body,"О приложении");
        setting(group,R.drawable.pc_permissions,"Разрешения Android",v->{
            try {a.startActivity(new Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                android.net.Uri.parse("package:"+a.getPackageName())));}
            catch(android.content.ActivityNotFoundException e){toast(a,"Откройте настройки приложения в Android");}
        });
        setting(group,R.drawable.pc_lock,"Конфиденциальность",v->new PhotoDialog(a).setTitle("Доступ к файлам")
            .setMessage("Приложение читает доступные фото и видео в выбранных папках. Для сверки оно использует хеши файлов. Загрузка начинается после подтверждения. Статусы сохраняются на телефоне после выхода из аккаунта.")
            .setPositiveButton("Закрыть",null).show());
        setting(group,R.drawable.pc_code,"PhotoCloud на GitHub",v->{
            try {a.startActivity(new Intent(Intent.ACTION_VIEW,android.net.Uri.parse("https://github.com/ilya12077/photocloud")));}
            catch(android.content.ActivityNotFoundException e){toast(a,"Не удалось открыть браузер");}
        });
        TextView footer=new TextView(a);
        footer.setText("PhotoCloud · версия "+version);
        footer.setTextSize(14);
        footer.setTextColor(a.getColor(R.color.pc_muted));
        footer.setPadding(pad,pad,pad,pad);
        footer.setGravity(Gravity.CENTER);
        body.addView(footer,-1,-2);
        screen.setContentView(withNavigation(a,scroll,Tab.SETTINGS,canSync,target->{
            screen.dismiss();
            if(target==Tab.SYNC)openSync(a,false);
            else if(a instanceof SyncActivity)((SyncActivity)a).openGallery(target);
            else ((ShareActivity)a).openGallery(target);
        }));
        screen.getWindow().setWindowAnimations(R.style.TabMotion);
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
