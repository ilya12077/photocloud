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
        new PhotoDialog(a,false).setTitle("Настройки приложения")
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
                    new PhotoDialog(a).setTitle("Доступно обновление")
                        .setMessage("PhotoCloud · сборка "+version+"\nКанал: "+label(branch)+"\n\nСкачать и установить обновление?")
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
        card.setPadding(dp(12),dp(18),dp(12),dp(12));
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
        actions = new ContentHeightRow(host);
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
    private void action(String value,int which,DialogInterface.OnClickListener listener) {
        boolean main = which==DialogInterface.BUTTON_POSITIVE;
        Button b=button(value,main);
        b.setGravity(Gravity.CENTER);
        b.setMinHeight(dp(52));
        b.setOnClickListener(v->{
            dialog.dismiss();
            if(listener!=null)listener.onClick(dialog,which);
        });
        if(main)positive=b;
        actions.setVisibility(View.VISIBLE);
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
            params.topMargin=dp(7);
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

// Let weighted children wrap at their assigned widths first. Equalize only
// within the resulting row, never against the height of the whole screen.
final class ContentHeightRow extends LinearLayout {
    ContentHeightRow(android.content.Context context) {
        super(context);
        setOrientation(HORIZONTAL);
        setBaselineAligned(false);
    }
    @Override protected void onMeasure(int widthSpec, int heightSpec) {
        super.onMeasure(widthSpec, heightSpec);
        int height = getMeasuredHeight() - getPaddingTop() - getPaddingBottom();
        for (int i = 0; i < getChildCount(); i++) {
            View child = getChildAt(i);
            LayoutParams params = (LayoutParams)child.getLayoutParams();
            if (child.getVisibility() == GONE || params.weight <= 0) continue;
            int target = Math.max(0, height - params.topMargin - params.bottomMargin);
            if (child.getMeasuredHeight() != target) {
                child.measure(MeasureSpec.makeMeasureSpec(child.getMeasuredWidth(), MeasureSpec.EXACTLY),
                    MeasureSpec.makeMeasureSpec(target, MeasureSpec.EXACTLY));
            }
        }
    }
}
