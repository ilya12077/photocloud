package ru.photocloud.share;

import android.app.*;
import android.content.*;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.database.sqlite.SQLiteDatabase;
import android.graphics.*;
import android.net.Uri;
import android.os.*;
import android.provider.MediaStore;
import android.util.Size;
import android.view.*;
import android.widget.*;
import java.io.*;
import java.net.HttpURLConnection;
import java.net.URL;
import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.*;
import org.json.*;

/** Foreground-only. Neither media URIs nor cookies cross the WebView bridge. */
public final class SyncActivity extends Activity {
    private final ExecutorService worker=Executors.newSingleThreadExecutor();
    private final ExecutorService previews=Executors.newFixedThreadPool(2);
    private final Handler ui=new Handler(Looper.getMainLooper());
    private volatile boolean closed;
    private final Set<HttpURLConnection> connections=ConcurrentHashMap.newKeySet();
    private boolean busy, asking;
    private enum PcState { CHECKING, READY, OFFLINE, UNAVAILABLE, UNCONFIGURED }
    private PcState pcState=PcState.CHECKING;
    private boolean foreground, authenticated, pcChecking;
    private final Runnable pcPoll=()->pollPc();
    private static final long PC_POLL_MS=5000;
    private String cookie;
    private volatile long deadline;
    private SharedPreferences prefs;
    private SQLiteDatabase db;
    private TextView status;
    private Button folders, send, sendAndExclude, selectAll, exclude, stopUpload;
    private ListView list;
    private GridView grid;
    private ViewMode mode;
    private boolean gridMode;
    private final Rows rows=new Rows();
    private final MediaTiles mediaTiles=new MediaTiles();
    private static final String[] FILTERS={"Все файлы","Новые","Загруженные","Исключённые","Ошибки","Требуют проверки"};
    private final List<Photo> visibleFiles=new ArrayList<>();
    private int filter;
    private Button filterButton, undoClear;
    private LinearLayout header;
    private boolean headerHidden;
    private final List<Photo> entries=new ArrayList<>();
    private final Map<String,Photo> covers=new HashMap<>();
    private final Map<String,Integer> albums=new TreeMap<>();
    private final Set<String> known=new HashSet<>(),removed=new HashSet<>(),extensions=new HashSet<>();
    private final Set<Long> uncertain=new HashSet<>();
    private final Set<String> serverHidden=new HashSet<>();
    private final Map<String,String> deletionVersions=new HashMap<>();
    private ProgressBar uploadBar;
    private TextView uploadStats;
    private SelectionSurface selectionSurface;
    private volatile boolean partial;
    private static final String INDEX_WAIT="Индекс сервера неполный. Повторим сверку автоматически через 30 с.";
    private final Runnable indexRetry=()->{
        if(!closed&&foreground&&authenticated&&partial&&!busy&&!asking&&hasAccess())
            startScan(false,true);
    };
    private void scheduleIndexRetry(){
        ui.removeCallbacks(indexRetry);
        if(partial&&foreground&&authenticated&&!busy&&!closed&&hasAccess())
            ui.postDelayed(indexRetry,30000);
    }
    private static final String OK="Загружено", NEW="Не загружено", DELETED="Удалено из архива",
        IGNORE="Исключено", SERVER_IGNORE="Исключено (на сервере)", REVIEW="Нужно проверить", ERROR="Ошибка", MISSING="Пропало из архива";
    private static final class Photo {
        Uri uri;
        String folder,name,stamp,sha,state,target,cachedState;
        long size,mtime,taken;
        volatile long hashedBytes;
        boolean selected;
    }

    private int dp(int value){return Math.round(value*getResources().getDisplayMetrics().density);}
    private Button button(String text,View.OnClickListener action){
        Button b=new Button(this);
        b.setAllCaps(false); b.setText(text); b.setOnClickListener(action);
        styleButton(b,0,false);
        return b;
    }
    private void styleButton(Button b,int icon,boolean primary){
        b.setBackgroundTintList(null);
        b.setStateListAnimator(null);
        b.setBackgroundResource(primary?R.drawable.pc_primary:R.drawable.pc_secondary);
        b.setSingleLine(false);b.setHorizontallyScrolling(false);b.setGravity(Gravity.CENTER);
        b.setMinHeight(dp(48));b.setMinWidth(0);
        b.setPadding(dp(12),dp(8),dp(12),dp(8));
        b.setTextSize(14);b.setTypeface(Typeface.create("sans-serif-medium",Typeface.NORMAL));
        android.content.res.ColorStateList tint=new android.content.res.ColorStateList(
            new int[][]{{-android.R.attr.state_enabled},{}},
            new int[]{getColor(R.color.pc_muted),getColor(primary?R.color.pc_on_accent:R.color.pc_ink)});
        b.setTextColor(tint);
        if(icon!=0){
            b.setCompoundDrawablesRelativeWithIntrinsicBounds(icon,0,0,0);
            b.setCompoundDrawablePadding(dp(7));
            b.setCompoundDrawableTintList(tint);
        }
    }
    private void post(Runnable action){ui.post(()->{if(!closed) action.run();});}
    private void lock(){
        if(closed)return;
        closed=true;
        list.setAdapter(null);
        grid.setAdapter(null);
        setResult(RESULT_CANCELED);
        finish();
    }
    @Override public void onCreate(Bundle state){
        super.onCreate(state);
        LinearLayout panel=new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setPadding(dp(16),0,dp(16),dp(8));
        header=new LinearLayout(this);
        header.setOrientation(LinearLayout.VERTICAL);
        header.setBackgroundColor(getColor(R.color.pc_canvas));
        header.setPadding(0,dp(8),0,0);
        header.setClickable(true);
        TextView title=new TextView(this);
        title.setText("Синхронизация");title.setTextSize(23);title.setTypeface(Typeface.create("sans-serif-medium",0));LinearLayout heading=new LinearLayout(this);
        heading.setGravity(Gravity.CENTER_VERTICAL);
        heading.addView(title,new LinearLayout.LayoutParams(0,-2,1));
        filter=getIntent().getBooleanExtra("excluded",false)?3:0;
        filterButton=button(FILTERS[filter]+" ▾",v->chooseFilter());
        filterButton.setMaxWidth(dp(156));
        heading.addView(filterButton);
        heading.setPadding(0,0,0,dp(8));
        header.addView(heading);
        LinearLayout tools=new LinearLayout(this);
        tools.setBaselineAligned(false);
        tools.setGravity(Gravity.CENTER_VERTICAL);
        folders=button("Папки",v->pick());
        styleButton(folders,R.drawable.pc_folder,false);
        tools.addView(folders,new LinearLayout.LayoutParams(0,ViewGroup.LayoutParams.WRAP_CONTENT,1));
        tools.addView(new View(this),dp(8),0);
        exclude=button("Исключить",v->changeSelectedExclusion());
        styleButton(exclude,R.drawable.pc_remove,false);
        // Let the folders button determine the row height in both selection modes.
        exclude.setMaxLines(2);
        exclude.setIncludeFontPadding(false);
        exclude.setPadding(dp(6),0,dp(6),0);
        exclude.setAutoSizeTextTypeUniformWithConfiguration(10,14,1,android.util.TypedValue.COMPLEX_UNIT_SP);
        tools.addView(exclude,new LinearLayout.LayoutParams(0,ViewGroup.LayoutParams.MATCH_PARENT,1));
        tools.setPadding(0,0,0,dp(8));
        header.addView(tools,new LinearLayout.LayoutParams(-1,ViewGroup.LayoutParams.WRAP_CONTENT));
        status=new TextView(this);showStatus("Проверяем вход…");status.setBackgroundResource(R.drawable.pc_card);
        status.setTextColor(getColor(R.color.pc_ink));status.setLineSpacing(dp(2),1);
        status.setPadding(dp(14),dp(12),dp(14),dp(12));panel.addView(status);
        uploadBar=new PhotoProgress(this);
        uploadBar.setMax(1000);uploadBar.setVisibility(View.GONE);
        panel.addView(uploadBar,new LinearLayout.LayoutParams(-1,dp(24)));
        uploadStats=new TextView(this);uploadStats.setVisibility(View.GONE);panel.addView(uploadStats);
        ImageButton refresh=new ImageButton(this);
        refresh.setImageResource(R.drawable.pc_refresh);
        refresh.setBackgroundResource(R.drawable.pc_setting_press);
        refresh.setContentDescription("Обновить список или пересчитать хеши");
        refresh.setOnClickListener(v->{
            if(busy||closed||asking)return;
            new PhotoDialog(this).setTitle("Сверка с архивом")
                .setItems(new String[]{"Обновить список","Пересчитать все хеши"},
                    (dialog,index)->manualScan(index==1)).show();
        });
        LinearLayout selectionBar=new LinearLayout(this);
        selectionBar.setBaselineAligned(false);
        selectionBar.setGravity(Gravity.CENTER_VERTICAL);
        selectAll=button("Выделить все",v->toggleAll());
        selectionBar.addView(selectAll);
        selectionBar.addView(new View(this),new LinearLayout.LayoutParams(0,1,1));
        selectionBar.addView(refresh,dp(48),dp(48));
        selectionBar.addView(new View(this),dp(8),1);
        mode=new ViewMode();
        mode.setOnClickListener(v->switchMode(!gridMode,true));
        selectionBar.addView(mode,dp(48),dp(48));
        selectionBar.setPadding(0,0,0,dp(8));
        header.addView(selectionBar);
        SelectionSurface content=new SelectionSurface();selectionSurface=content;
        list=new ListView(this);list.setAdapter(rows);list.setDivider(new android.graphics.drawable.ColorDrawable(Color.TRANSPARENT));list.setDividerHeight(dp(7));
        content.addView(list,new FrameLayout.LayoutParams(-1,-1));
        grid=new GridView(this);
        grid.setNumColumns(3);
        grid.setStretchMode(GridView.STRETCH_COLUMN_WIDTH);
        grid.setHorizontalSpacing(dp(8));grid.setVerticalSpacing(dp(9));
        grid.setAdapter(mediaTiles);
        content.addView(grid,new FrameLayout.LayoutParams(-1,-1));
        // The inset stays constant during scrolling. Only the overlay moves.
        FrameLayout viewport=new FrameLayout(this);
        viewport.addView(content,-1,-1);
        viewport.addView(header,-1,-2);
        panel.addView(viewport,new LinearLayout.LayoutParams(-1,0,1));
        for(AbsListView view:new AbsListView[]{grid,list}){
            view.setClipToPadding(false);
            view.setOnScrollListener(new HeaderScroll());
        }
        header.addOnLayoutChangeListener((v,l,t,r,b,ol,ot,or,ob)->{
            int h=b-t;
            if(h==list.getPaddingTop())return;
            list.setPadding(0,h,0,0);
            grid.setPadding(0,h,0,0);
            header.animate().cancel();
            header.setTranslationY(headerHidden?-h:0);
        });
        switchMode(getPreferences(MODE_PRIVATE).getBoolean("grid",false),false);
        undoClear=button("Отменить снятие выделения",v->{});
        undoClear.setVisibility(View.GONE);
        panel.addView(undoClear,new LinearLayout.LayoutParams(-1,-2));
        send=button("Загрузить",v->confirm(false));
        styleButton(send,R.drawable.pc_upload,true);
        LinearLayout.LayoutParams sendParams=new LinearLayout.LayoutParams(-1,-2);
        sendParams.topMargin=dp(8);panel.addView(send,sendParams);
        sendAndExclude=button("Исключить остальные и загрузить",v->confirm(true));
        sendAndExclude.setTextSize(13);
        LinearLayout.LayoutParams extra=new LinearLayout.LayoutParams(-1,-2);
        extra.topMargin=dp(8);
        panel.addView(sendAndExclude,extra);
        stopUpload=button("Остановить загрузку",v->confirmStop());
        stopUpload.setVisibility(View.GONE);
        panel.addView(stopUpload,new LinearLayout.LayoutParams(-1,-2));
        setContentView(Channels.withNavigation(this,panel,Channels.Tab.SYNC,true,target->{
            if(closed)return;
            if(target==Channels.Tab.SETTINGS){
                if(authenticated)Channels.settings(this,true);
            }else openGallery(target);
        }));
        if(Build.VERSION.SDK_INT>=33)
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT,this::leaveSync);
        cookie=sessionCookie();
        if(cookie==null){lock();return;}
        setBusy(true);
        worker.execute(()->{
            try{
                JSONObject me=request("me",null,-1);
                if(!"admin".equals(me.getString("role")))throw new IOException();
                deadline=SystemClock.elapsedRealtime()+me.getLong("session_left")*1000;
                String key=hex(digest().digest((ShareActivity.HOME+"\n"+me.getString("user")).getBytes("UTF-8")));
                prefs=getSharedPreferences("sync-"+key,MODE_PRIVATE);
                db=openOrCreateDatabase("sync-"+key+".db",MODE_PRIVATE,null);
                db.execSQL("CREATE TABLE IF NOT EXISTS files(uri TEXT PRIMARY KEY,stamp TEXT,sha TEXT,status TEXT)");
                db.execSQL("CREATE TABLE IF NOT EXISTS history(sha TEXT PRIMARY KEY,status TEXT)");
                db.beginTransaction();
                try{
                    db.execSQL("CREATE TABLE IF NOT EXISTS exclusions(sha TEXT PRIMARY KEY)");
                    db.execSQL("CREATE TABLE IF NOT EXISTS restored_deletions(sha TEXT PRIMARY KEY, version TEXT NOT NULL)");
                    db.execSQL("INSERT OR IGNORE INTO exclusions SELECT sha FROM history WHERE status=?",new Object[]{IGNORE});
                    db.execSQL("DELETE FROM history WHERE status=?",new Object[]{IGNORE});
                    db.setTransactionSuccessful();
                }finally{db.endTransaction();}
                post(()->{
                    ui.postDelayed(this::lock,Math.max(0,deadline-SystemClock.elapsedRealtime()+1100));
                    authenticated=true;
                    setBusy(false);
                    if(hasAccess())checkMediaAccess();else permissions();
                    schedulePcPoll(0);
                });
            }catch(Exception e){post(()->{toast("Нужен вход администратора и сервер версии 1.17.0 или новее");lock();});}
        });
    }
    private boolean granted(String p){return checkSelfPermission("android.permission."+p)==PackageManager.PERMISSION_GRANTED;}
    private boolean hasAccess(){
        return Build.VERSION.SDK_INT<33?granted("READ_EXTERNAL_STORAGE"):
            granted("READ_MEDIA_IMAGES")||granted("READ_MEDIA_VIDEO")||granted("READ_MEDIA_VISUAL_USER_SELECTED");
    }
    private boolean fullMedia(){
        return Build.VERSION.SDK_INT<33 ? granted("READ_EXTERNAL_STORAGE") :
            granted("READ_MEDIA_IMAGES") && granted("READ_MEDIA_VIDEO");
    }
    private boolean accessExplained;
    private void checkMediaAccess(){
        if(closed||busy||asking)return;
        if(fullMedia()||accessExplained){
            if(hasAccess())startScan(false);else noMediaAccess();
            return;
        }
        accessExplained=true;
        boolean limited=hasAccess();
        new PhotoDialog(this)
            .setTitle(limited?"Частичный доступ к фото и видео":"Нет доступа к фото и видео")
            .setMessage((limited?"PhotoCloud видит только часть медиатеки. В выбранных папках могут не отображаться файлы. ":"")+
                "Для сверки всей медиатеки откройте «Разрешения» → «Фото и видео» и выберите «Разрешить все».")
            .setPositiveButton("Настройки",(dialog,which)->{
                try {
                    startActivityForResult(new Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                        Uri.parse("package:"+getPackageName())),42);
                } catch(ActivityNotFoundException e){permissions();}
            })
            .setNegativeButton(limited?"Продолжить":"Позже",(dialog,which)->checkMediaAccess())
            .setOnCancelListener(dialog->checkMediaAccess()).show();
    }
    @Override protected void onActivityResult(int request,int result,Intent data){
        super.onActivityResult(request,result,data);
        if(request!=42||closed||!authenticated)return;
        if(hasAccess())startScan(false);
        else noMediaAccess();
    }
    private void noMediaAccess(){
        albums.clear();covers.clear();entries.clear();setBusy(false);
        showStatus("Нет доступа к фото и видео. Настройки папок сохранены.");
    }
    private void manualScan(boolean force){
        if(busy||closed||asking)return;
        if(hasAccess())startScan(force);else permissions();
    }
    private void permissions(){
        List<String> names=new ArrayList<>();
        if(Build.VERSION.SDK_INT>=33){
            names.add("READ_MEDIA_IMAGES");names.add("READ_MEDIA_VIDEO");
            if(Build.VERSION.SDK_INT>=34)names.add("READ_MEDIA_VISUAL_USER_SELECTED");
        }else names.add("READ_EXTERNAL_STORAGE");
        names.add("ACCESS_MEDIA_LOCATION");
        asking=true;
        requestPermissions(names.stream().map(n->"android.permission."+n).toArray(String[]::new),10);
    }
    @Override public void onRequestPermissionsResult(int code,String[] p,int[] results){
        super.onRequestPermissionsResult(code,p,results);
        asking=false;
        checkMediaAccess();
    }
    private void toast(String msg){Toast.makeText(this,msg,Toast.LENGTH_LONG).show();}
    private void setBusy(boolean b){
        cancelUndo();
        busy=b;filterButton.setEnabled(!b);folders.setEnabled(!b);send.setEnabled(false);
        refreshViews();updateActions();
        if(!b)schedulePcPoll(0);
        scheduleIndexRetry();
    }
    private void schedulePcPoll(long delay){
        ui.removeCallbacks(pcPoll);
        if(foreground&&authenticated&&!closed)ui.postDelayed(pcPoll,delay);
    }
    // Same readiness endpoint as the web gallery. It never wakes the PC.
    private PcState readPcState(){
        try{
            JSONObject data=request("upload/folders",null,-1);
            if(!data.getBoolean("pc_online"))return PcState.OFFLINE;
            return data.getBoolean("ready")?PcState.READY:PcState.UNCONFIGURED;
        }catch(Exception e){return PcState.UNAVAILABLE;}
    }
    private String pcLabel(PcState state){
        switch(state){
            case OFFLINE:return "ПК выключен";
            case UNAVAILABLE:return "ПК недоступен";
            case UNCONFIGURED:return "Загрузка недоступна";
            case CHECKING:return "Проверяем ПК…";
            default:return "";
        }
    }
    private void pollPc(){
        if(closed||!foreground||!authenticated)return;
        if(busy||pcChecking){schedulePcPoll(PC_POLL_MS);return;}
        pcChecking=true;
        worker.execute(()->{
            PcState result=readPcState();
            post(()->{
                pcChecking=false;
                pcState=result;
                updateActions();
                schedulePcPoll(PC_POLL_MS);
            });
        });
    }
    private void pick(){
        if(busy||closed||prefs==null||isFinishing()||isDestroyed())return;
        List<String> options=new ArrayList<>(albums.keySet());
        for(String p:prefs.getStringSet("folders",Collections.emptySet()))if(!options.contains(p))options.add(p);
        if(options.isEmpty()&&!fullMedia()){toast("Нет видимых файлов. Проверьте доступ к фото и видео.");return;}
        if(options.isEmpty()){toast("Нет доступных папок. Проверьте разрешения.");return;}
        FolderTiles tiles=new FolderTiles();
        ScrollView scroll=new ScrollView(this);
        LinearLayout content=new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(0,0,0,0);
        scroll.addView(content,new ScrollView.LayoutParams(-1,-2));
        for(String p:options){
            FolderTile tile=new FolderTile();
            tile.bind(p);
            tile.setOnClickListener(v->{
                if(closed)return;
                tiles.save(p,prefs.contains("to:"+p)?null:tiles.targetFor(p));
                v.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK);
            });
            tile.setOnLongClickListener(v->{if(!closed)tiles.destinationDialog(p);return true;});
            tiles.views.put(p,tile);
            LinearLayout.LayoutParams cell=new LinearLayout.LayoutParams(-1,-2);
            cell.bottomMargin=dp(8);
            content.addView(tile,cell);
        }
        PhotoDialog picker=new PhotoDialog(this).setTitle("Папки телефона")
            .setMessage("Нажмите, чтобы выбрать папку. Удерживайте, чтобы изменить путь загрузки.")
            .setView(scroll).setPositiveButton("Готово",null);
        picker.setOnDismissListener(d->{if(tiles.changed&&!closed)startScan(false);});
        picker.show();
    }
    private final class FolderTile extends LinearLayout {
        final TextView count, path, fullPath, target;
        final ImageView preview;
        final CheckBox check;
        FolderTile(){
            super(SyncActivity.this);
            setOrientation(VERTICAL);
            setPadding(dp(10),dp(6),dp(10),dp(10));
            LinearLayout header=new LinearLayout(getContext());
            header.setGravity(Gravity.CENTER_VERTICAL);
            preview=new ImageView(getContext());
            preview.setScaleType(ImageView.ScaleType.CENTER_CROP);
            preview.setBackgroundResource(R.drawable.pc_thumb);
            preview.setClipToOutline(true);
            header.addView(preview,dp(52),dp(52));
            LinearLayout labels=new LinearLayout(getContext());
            labels.setOrientation(VERTICAL);
            labels.setPadding(dp(10),0,dp(4),0);
            path=line(16,2);
            path.setTypeface(Typeface.DEFAULT_BOLD);
            labels.addView(path);
            count=line(14,1);
            labels.addView(count);
            header.addView(labels,new LinearLayout.LayoutParams(0,-2,1));
            check=new CheckBox(getContext());
            check.setFocusable(false);
            check.setClickable(false);
            check.setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
            header.addView(check);
            addView(header);
            fullPath=new TextView(getContext());
            fullPath.setTextSize(12);
            fullPath.setTextColor(getColor(R.color.pc_muted));
            addView(fullPath,new LinearLayout.LayoutParams(-1,-2));
            target=line(13,2);
            addView(target);
        }
        TextView line(int size,int lines){
            TextView t=new TextView(getContext());
            t.setTextSize(size);
            t.setMaxLines(lines);
            t.setEllipsize(android.text.TextUtils.TruncateAt.END);
            return t;
        }
        void bind(String p){
            Photo cover=covers.get(p);
            if(cover!=null)bindPreview(preview,cover,dp(52));
            else preview.setImageResource(R.drawable.pc_folder);
            boolean on=prefs.contains("to:"+p);
            int accent=on?getColor(R.color.pc_accent):getColor(R.color.pc_muted);
            android.graphics.drawable.GradientDrawable bg=new android.graphics.drawable.GradientDrawable();
            bg.setCornerRadius(dp(16));
            bg.setColor(getColor(on?R.color.pc_selected:R.color.pc_surface));
            bg.setStroke(dp(on?2:1),on?accent:getColor(R.color.pc_line));
            setBackground(bg);
            check.setButtonTintList(android.content.res.ColorStateList.valueOf(accent));
            check.setChecked(on);
            count.setTextColor(accent);
            count.setText(albums.containsKey(p) ? (fullMedia()?"Файлов: ":"Видно: ")+albums.get(p) : (fullMedia()?"Не найдено":"Нет видимых"));
            path.setTextColor(getColor(R.color.pc_ink));
            String full=p.replaceAll("/+$","");
            int cut=full.lastIndexOf('/')+1;
            path.setText(cut==0?p:full.substring(cut));
            fullPath.setText(full.isEmpty()?p:full);
            target.setTextColor(accent);
            target.setText(on?"→ "+destination(p):"Не выбрана");
            setContentDescription(p+", "+count.getText()+", "+(on?"Выбрана, ":"")+target.getText());
        }
    }
    private final class FolderTiles {
        final Map<String,FolderTile> views=new LinkedHashMap<>();
        boolean changed;
        private void destinationDialog(String p){
            EditText dest=new EditText(SyncActivity.this);
            dest.setBackgroundResource(R.drawable.pc_card);
            dest.setPadding(dp(12),dp(12),dp(12),dp(12));
            FrameLayout field=new FrameLayout(SyncActivity.this);
            field.setPadding(0,dp(8),0,dp(4));field.addView(dest,-1,-2);
            dest.setSingleLine(true);dest.setHint("Корень архива");
            dest.setText(targetFor(p));
            new PhotoDialog(SyncActivity.this).setTitle("Куда загружать")
                .setMessage(p+"\n\nОставьте путь пустым для корня галереи.")
                .setView(field).setPositiveButton("Сохранить",(d,i)->{
                    String value=dest.getText().toString().trim();
                    if(prefs.contains("to:"+p))save(p,value);
                    else prefs.edit().putString("last:"+p,value).apply();
                }).setNegativeButton("Отмена",null).show();
        }
        private String targetFor(String p){
            return prefs.getString("to:"+p,prefs.getString("last:"+p,p.replaceAll("/+$","")));
        }
        private void save(String p,String dest){
            Set<String> selected=new HashSet<>(prefs.getStringSet("folders",Collections.emptySet()));
            if(dest==null)selected.remove(p);else selected.add(p);
            prefs.edit().putString("last:"+p,dest==null?targetFor(p):dest)
                .putString("to:"+p,dest).putStringSet("folders",selected).apply();
            changed=true;
            FolderTile tile=views.get(p);
            if(tile!=null)tile.bind(p);
        }
    }
    private String destination(String p){
        String s=prefs.getString("to:"+p,"");
        return s.isEmpty()?"Корень архива":s;
    }
    private void startScan(boolean force){startScan(force,false);}
    private void startScan(boolean force,boolean retry){
        if(busy||closed)return;
        Map<Uri,String> selected=new HashMap<>();
        if(retry){
            for(Photo f:entries)if(f.selected&&uploadable(f))selected.put(f.uri,f.sha);
        }else entries.clear();
        setBusy(true);
        showStatus("Проверяем доступность ПК…");
        worker.execute(()->{
            try{
                PcState ready=readPcState();
                post(()->{pcState=ready;updateActions();});
                post(()->showStatus("Получаем индекс сервера…"));
                snapshot();
                if(retry&&partial){
                    post(()->{setBusy(false);summary();});
                    return;
                }
                post(()->showStatus("Сверяем файлы на телефоне…"));
                List<Photo> files=photos();
                List<Photo> result=scanFiles(files,force);
                result.sort(mediaOrder());
                post(()->{
                    for(Photo f:result)if(uploadable(f)&&f.sha.equals(selected.get(f.uri)))f.selected=true;
                    entries.clear();entries.addAll(result);setBusy(false);summary();
                    if(!albums.isEmpty()&&!prefs.contains("folders"))pick();
                });
            }catch(Exception e){post(()->{if(retry)partial=true;setBusy(false);showStatus("Сверка недоступна. Проверьте связь, доступ к медиа и версию сервера.");});}
        });
    }

    private void snapshot() throws Exception {
        JSONObject data=request("upload/sync",null,-1);
        known.clear();removed.clear();extensions.clear();uncertain.clear();
        for(String key:new String[]{"known","removed","extensions","uncertain"}){
            JSONArray arr=data.getJSONArray(key);
            for(int i=0;i<arr.length();i++){
                if(key.equals("uncertain"))uncertain.add(arr.getLong(i));
                else (key.equals("known")?known:key.equals("removed")?removed:extensions).add(arr.getString(i));
            }
        }
        serverHidden.clear();deletionVersions.clear();
        JSONArray hidden=data.optJSONArray("excluded");
        if(hidden!=null)for(int i=0;i<hidden.length();i++)serverHidden.add(hidden.getString(i));
        JSONObject versions=data.optJSONObject("removed_versions");
        for(String sha:removed)deletionVersions.put(sha,versions==null?"0":versions.optString(sha,"0"));
        partial=data.getBoolean("partial");
    }
    private List<Photo> photos() throws Exception{
        List<Photo> result=new ArrayList<>();
        albums.clear();covers.clear();
        boolean modern=Build.VERSION.SDK_INT>=30;
        String[] columns=modern?new String[]{"_id","relative_path","_display_name","_size","date_modified","generation_modified","datetaken"}:
            new String[]{"_id","relative_path","_display_name","_size","date_modified","datetaken"};
        for(String volume:MediaStore.getExternalVolumeNames(this)){
            String version=modern?MediaStore.getVersion(this,volume):MediaStore.getVersion(this);
            for(Uri collection:new Uri[]{MediaStore.Images.Media.getContentUri(volume),MediaStore.Video.Media.getContentUri(volume)}){
                try(Cursor c=getContentResolver().query(collection,columns,"is_pending=0",null,"date_modified DESC")){
                    if(c==null)throw new IOException();
                    while(c.moveToNext()){
                        check();
                        String path=c.getString(1),name=c.getString(2);
                        if(path==null||name==null||name.lastIndexOf('.')<0||
                            !extensions.contains(name.substring(name.lastIndexOf('.')).toLowerCase(Locale.ROOT)))continue;
                        if(!volume.equals("external_primary"))path=volume+"/"+path;
                        albums.put(path,albums.getOrDefault(path,0)+1);
                        Photo cover=covers.get(path);
                        long modified=c.getLong(4);
                        if(cover==null||modified>cover.mtime){
                            Photo latest=new Photo();
                            latest.uri=ContentUris.withAppendedId(collection,c.getLong(0));
                            latest.mtime=modified;
                            covers.put(path,latest);
                        }
                        if(!prefs.contains("to:"+path))continue;
                        Photo f=new Photo();
                        f.uri=ContentUris.withAppendedId(collection,c.getLong(0));
                        f.folder=path;f.target=prefs.getString("to:"+path,"");f.name=name;
                        f.size=c.getLong(3);f.mtime=c.getLong(4);f.taken=c.getLong(modern?6:5);
                        f.stamp=version+":"+f.size+":"+f.mtime+":"+(modern?c.getLong(5):name)+":"+granted("ACCESS_MEDIA_LOCATION");
                        result.add(f);
                    }
                }
            }
        }
        return result;
    }
    private InputStream open(Photo f)throws IOException{
        Uri source=granted("ACCESS_MEDIA_LOCATION")?MediaStore.setRequireOriginal(f.uri):f.uri;
        InputStream in=getContentResolver().openInputStream(source);
        if(in==null)throw new IOException();
        return in;
    }
    private static MessageDigest digest()throws Exception{return MessageDigest.getInstance("SHA-256");}
    private static String hex(byte[] data){
        StringBuilder s=new StringBuilder();
        for(byte b:data)s.append(Character.forDigit((b>>4)&15,16)).append(Character.forDigit(b&15,16));
        return s.toString();
    }
    private static final int SCAN_BATCH=100;
    private List<Photo> scanFiles(List<Photo> files,boolean force)throws Exception{
        Set<String> seen=new HashSet<>();
        List<Photo> result=new ArrayList<>();
        int threads=Math.max(2,Math.min(4,Runtime.getRuntime().availableProcessors()/2));
        ExecutorService pool=Executors.newFixedThreadPool(threads);
        ThreadLocal<byte[]> buffers=ThreadLocal.withInitial(()->new byte[131072]);
        CompletionService<Void> jobs=new ExecutorCompletionService<>(pool);
        long nextUpdate=0;
        try{
            for(int start=0;start<files.size();start+=SCAN_BATCH){
                check();
                int end=Math.min(start+SCAN_BATCH,files.size());
                List<Photo> batch=files.subList(start,end);
                if(!force)loadCache(batch);
                int pending=0;
                long bytesToHash=0;
                for(Photo f:batch){
                    if(f.sha!=null&&f.size>0&&f.size<=4294967296L)continue;
                    if(f.size>0&&f.size<=4294967296L)bytesToHash+=f.size;
                    jobs.submit(()->{
                        check();
                        try{identify(f,buffers.get());}
                        catch(Exception e){check();f.state=ERROR;f.sha=null;}
                        return null;
                    });
                    pending++;
                }
                while(pending>0){
                    check();
                    long now=SystemClock.elapsedRealtime();
                    if(now>=nextUpdate){
                        int done=end-pending;
                        long hashed=0;
                        for(Photo f:batch)hashed+=f.hashedBytes;
                        String detail=bytesToHash>0?" · "+byteSize(hashed)+" из "+byteSize(bytesToHash):"";
                        post(()->showStatus("Вычисляется хэш SHA-256 на телефоне"+detail+
                            "\nПроверено файлов: "+done+" из "+files.size()));
                        nextUpdate=now+500;
                    }
                    Future<Void> completed=jobs.poll(500,TimeUnit.MILLISECONDS);
                    if(completed!=null){completed.get();pending--;}
                }
                check();
                // Preserve MediaStore order when several folders contain the same file.
                int first=result.size();
                List<String> hashes=new ArrayList<>();
                for(Photo f:batch){
                    if(f.sha!=null){
                        if(!seen.add(f.sha))continue;
                        hashes.add(f.sha);
                    }
                    result.add(f);
                }
                saveBatch(result.subList(first,result.size()),hashes);
            }
            return result;
        }finally{pool.shutdownNow();}
    }
    private static String placeholders(int size){
        return String.join(",",Collections.nCopies(size,"?"));
    }
    private void loadCache(List<Photo> batch){
        Map<String,Photo> byUri=new HashMap<>();
        for(Photo f:batch)byUri.put(f.uri.toString(),f);
        String[] keys=byUri.keySet().toArray(new String[0]);
        try(Cursor c=db.rawQuery("SELECT uri,stamp,sha,status FROM files WHERE uri IN ("+
                placeholders(keys.length)+")",keys)){
            while(c.moveToNext()){
                Photo f=byUri.get(c.getString(0));
                if(f!=null&&f.stamp.equals(c.getString(1))){
                    f.sha=c.getString(2);
                    f.cachedState=c.getString(3);
                }
            }
        }
    }
    private void identify(Photo f,byte[] buf)throws Exception{
        if(f.size<=0||f.size>4294967296L)throw new IOException();
        if(f.sha!=null)return;
        MessageDigest hash=digest();
        long count=0;
        try(InputStream in=open(f)){
            int n;
            while((n=in.read(buf))!=-1){check();hash.update(buf,0,n);count+=n;f.hashedBytes=count;}
        }
        if(count!=f.size)throw new IOException();
        f.sha=hex(hash.digest());
    }
    private void saveBatch(List<Photo> batch,List<String> hashes){
        if(hashes.isEmpty())return;
        Map<String,String> prior=new HashMap<>();
        try(Cursor c=db.rawQuery("SELECT sha,status FROM history WHERE sha IN ("+
                placeholders(hashes.size())+")",hashes.toArray(new String[0]))){
            while(c.moveToNext())prior.put(c.getString(0),c.getString(1));
        }
        Set<String> excluded=new HashSet<>();
        try(Cursor c=db.rawQuery("SELECT sha FROM exclusions WHERE sha IN ("+
                placeholders(hashes.size())+")",hashes.toArray(new String[0]))){
            while(c.moveToNext())excluded.add(c.getString(0));
        }
        Map<String,String> restored=new HashMap<>();
        try(Cursor c=db.rawQuery("SELECT sha,version FROM restored_deletions WHERE sha IN ("+
                placeholders(hashes.size())+")",hashes.toArray(new String[0]))){
            while(c.moveToNext())restored.put(c.getString(0),c.getString(1));
        }
        boolean dirty=false;
        for(Photo f:batch){
            if(f.sha==null)continue;
            String past=prior.get(f.sha);
            f.state=classify(f,past,excluded.contains(f.sha),
                restored.containsKey(f.sha)&&restored.get(f.sha).equals(deletionVersions.get(f.sha)));
            f.selected=false;
            if(!f.state.equals(f.cachedState)||(OK.equals(f.state)&&!OK.equals(past))
                    ||(known.contains(f.sha)&&restored.containsKey(f.sha)))dirty=true;
        }
        if(!dirty)return;
        db.beginTransaction();
        try{
            for(Photo f:batch){
                if(f.sha==null)continue;
                if(known.contains(f.sha)&&restored.containsKey(f.sha))
                    db.delete("restored_deletions","sha=?",new String[]{f.sha});
                if(OK.equals(f.state)&&!OK.equals(prior.get(f.sha)))remember(f.sha,OK);
                if(!f.state.equals(f.cachedState))persist(f);
            }
            db.setTransactionSuccessful();
        }finally{db.endTransaction();}
    }
    private String classify(Photo f,String past,boolean excluded,boolean restored){
        if(serverHidden.contains(f.sha))return SERVER_IGNORE;
        if(known.contains(f.sha))return OK;
        if(excluded)return IGNORE;
        if(removed.contains(f.sha))return restored?DELETED:IGNORE;
        if(OK.equals(past))return MISSING;
        if(uncertain.contains(f.size))return REVIEW;
        return NEW;
    }
    private void remember(String sha,String state){
        db.execSQL("INSERT OR REPLACE INTO history VALUES(?,?)",new Object[]{sha,state});
    }
    private void persist(Photo f){
        db.execSQL("INSERT OR REPLACE INTO files VALUES(?,?,?,?)",new Object[]{f.uri.toString(),f.stamp,f.sha,f.state});
    }
    private boolean selectable(Photo f){return f.sha!=null&&!OK.equals(f.state)&&!SERVER_IGNORE.equals(f.state);}
    private static long mediaDate(Photo f){return f.taken>0?f.taken:f.mtime*1000;}
    private static Comparator<Photo> mediaOrder(){
        return Comparator.comparingInt((Photo f)->IGNORE.equals(f.state)||SERVER_IGNORE.equals(f.state)?1:OK.equals(f.state)?2:0)
            .thenComparing(Comparator.comparingLong((Photo f)->mediaDate(f)).reversed());
    }
    private void resort(){entries.sort(mediaOrder());refreshViews();}
    private String dateLabel(Photo f){
        long date=mediaDate(f);
        return date>0?new java.text.SimpleDateFormat("d MMMM",new Locale("ru")).format(new Date(date))+" · ":"";
    }
    private boolean uploadable(Photo f){return selectable(f)&&!IGNORE.equals(f.state);}
    private int category(Photo f){
        if(NEW.equals(f.state))return 1;
        if(OK.equals(f.state))return 2;
        if(IGNORE.equals(f.state)||SERVER_IGNORE.equals(f.state))return 3;
        if(ERROR.equals(f.state))return 4;
        return 5;
    }
    private void chooseFilter(){
        if(busy||closed)return;
        new PhotoDialog(this).setTitle("Показать файлы")
            .setSingleChoiceItems(FILTERS,filter,(d,index)->{
                if(index==filter||closed||busy)return;
                cancelUndo();
                filter=index;
                filterButton.setText(FILTERS[index]+" ▾");
                for(Photo f:entries)f.selected=false;
                refreshViews();summary();
                (gridMode?grid:list).setSelection(0);
            }).show();
    }
    private void refreshViews(){
        visibleFiles.clear();
        for(Photo f:entries)if(filter==0||filter==category(f))visibleFiles.add(f);
        rows.notifyDataSetChanged();mediaTiles.notifyDataSetChanged();
    }
    private void hideHeader(boolean hide){
        if(headerHidden==hide)return;
        headerHidden=hide;
        header.animate().translationY(hide?-header.getHeight():0).setDuration(190)
            .setInterpolator(new android.view.animation.DecelerateInterpolator()).start();
    }
    private final class HeaderScroll implements AbsListView.OnScrollListener {
        private int first=-1,top,distance;
        private boolean scrolling;
        @Override public void onScrollStateChanged(AbsListView view,int state){
            scrolling=state!=SCROLL_STATE_IDLE;
            if(!scrolling)distance=0;
        }
        @Override public void onScroll(AbsListView view,int pos,int count,int total){
            if(view!=selectionSurface.active())return;
            View child=view.getChildAt(0);
            int y=child==null?0:child.getTop();
            int delta=pos==first?top-y:Integer.compare(pos,first)*dp(12);
            first=pos;top=y;
            if(child==null||(pos==0&&y>=view.getPaddingTop())){
                hideHeader(false);
                distance=0;
                return;
            }
            if(!scrolling||selectionSurface.dragging||delta==0)return;
            if((distance>0)!=(delta>0))distance=0;
            distance+=delta;
            if(distance<=-dp(10))hideHeader(false);
            // Do not uncover the empty top inset on short lists.
            if(distance>=dp(10)&&(pos>0||y<=0))hideHeader(true);
        }
    }
    private void switchMode(boolean showGrid,boolean save){
        hideHeader(false);
        int first=(gridMode?grid:list).getFirstVisiblePosition();
        gridMode=showGrid;
        list.setVisibility(showGrid?View.GONE:View.VISIBLE);
        grid.setVisibility(showGrid?View.VISIBLE:View.GONE);
        if(save){
            refreshViews();
            (showGrid?grid:list).setSelection(Math.max(0,first));
            getPreferences(MODE_PRIVATE).edit().putBoolean("grid",showGrid).apply();
        }
        mode.setContentDescription(showGrid?"Показать списком":"Показать сеткой");
        mode.invalidate();
    }
    private boolean bulkSelectable(Photo f){return selectable(f)&&(filter==3?IGNORE.equals(f.state):NEW.equals(f.state));}
    private final Runnable hideUndo=()->{
        undoClear.setVisibility(View.GONE);
        undoClear.setOnClickListener(null);
    };
    private void cancelUndo(){
        ui.removeCallbacks(hideUndo);
        hideUndo.run();
    }
    private void toggleAll(){
        if(busy)return;
        boolean anyNew=false,allNew=true,anySelected=false;
        for(Photo f:visibleFiles){
            if(bulkSelectable(f)){anyNew=true;allNew&=f.selected;}
            if(selectable(f)&&f.selected)anySelected=true;
        }
        if(!anyNew&&!anySelected)return;
        boolean clear=!anyNew||allNew;
        cancelUndo();
        if(clear){
            List<Photo> previous=new ArrayList<>();
            for(Photo f:visibleFiles)if(f.selected)previous.add(f);
            undoClear.setOnClickListener(v->{
                cancelUndo();
                for(Photo f:previous)if(selectable(f))f.selected=true;
                refreshViews();summary();
            });
            undoClear.setVisibility(View.VISIBLE);
            ui.postDelayed(hideUndo,5000);
        }
        for(Photo f:visibleFiles)f.selected=!clear&&bulkSelectable(f);
        refreshViews();summary();
    }
    private void updateActions(){
        int availableNew=0,selectedNew=0,selected=0,toUpload=0,toRestore=0;
        long bytes=0;
        for(Photo f:visibleFiles){
            if(!selectable(f))continue;
            if(bulkSelectable(f)){
                availableNew++;
                if(f.selected)selectedNew++;
            }
            if(!f.selected)continue;
            selected++;
            if(uploadable(f)){toUpload++;bytes+=f.size;}else toRestore++;
        }
        boolean clear=availableNew>0?availableNew==selectedNew:selected>0;
        selectAll.setText(clear?"Снять выделение":"Выделить все");
        selectAll.setEnabled(!busy&&(availableNew>0||selected>0));
        exclude.setText(toUpload==0&&toRestore>0?"Вернуть в синхронизацию":"Исключить");
        exclude.setVisibility(selected>0?View.VISIBLE:View.GONE);
        send.setVisibility(toUpload>0&&uploadStats.getVisibility()!=View.VISIBLE?View.VISIBLE:View.GONE);
        exclude.setEnabled(!busy&&!partial&&(toUpload>0||toRestore>0));
        send.setText(pcState==PcState.READY?
            String.format(Locale.getDefault(),"Загрузить %d · %.1f МБ",toUpload,bytes/1e6):pcLabel(pcState));
        send.setEnabled(!busy&&toUpload>0&&!partial&&pcState==PcState.READY);
        boolean hasOther=false;
        if(send.isEnabled()){
            for(Photo f:entries)if(!f.selected&&uploadable(f)){hasOther=true;break;}
        }
        sendAndExclude.setVisibility(hasOther?View.VISIBLE:View.GONE);
        sendAndExclude.setEnabled(send.isEnabled());
    }
    private void changeSelectedExclusion(){
        if(busy||partial)return;
        boolean hasIncluded=false,hasExcluded=false;
        for(Photo f:visibleFiles){
            if(!f.selected||!selectable(f))continue;
            if(uploadable(f))hasIncluded=true;
            else if(IGNORE.equals(f.state))hasExcluded=true;
        }
        if(hasIncluded)changeExclusion(true);
        else if(hasExcluded)changeExclusion(false);
    }
    private void changeExclusion(boolean ignoring){
        if(busy||partial)return;
        List<Photo> batch=new ArrayList<>();
        for(Photo f:visibleFiles)if(f.selected&&selectable(f)&&(ignoring?uploadable(f):IGNORE.equals(f.state)))batch.add(f);
        if(batch.isEmpty())return;
        String action=ignoring?"Исключить":"Вернуть";
        new PhotoDialog(this).setTitle(action+" "+batch.size()+" файлов?")
            .setMessage(ignoring?"Файлы останутся на телефоне, но не будут предлагаться для загрузки.":"Файлы снова будут учитываться при сверке с архивом.")
            .setPositiveButton(action,(d,i)->applyExclusion(batch,ignoring)).setNegativeButton("Отмена",null).show();
    }
    private int writeExclusions(List<Photo> batch,boolean ignoring,Map<Photo,String> states)throws IOException{
        int changed=0;
        db.beginTransaction();
        try{
            for(Photo f:batch){
                check();
                if(serverHidden.contains(f.sha)){states.put(f,SERVER_IGNORE);continue;}
                if(known.contains(f.sha)){states.put(f,OK);remember(f.sha,OK);continue;}
                if(ignoring){
                    db.execSQL("INSERT OR IGNORE INTO exclusions(sha) VALUES(?)",new Object[]{f.sha});
                    db.delete("restored_deletions","sha=?",new String[]{f.sha});
                    states.put(f,IGNORE);
                }else{
                    db.delete("exclusions","sha=?",new String[]{f.sha});
                    String past=null;
                    try(Cursor c=db.rawQuery("SELECT status FROM history WHERE sha=?",new String[]{f.sha})){
                        if(c.moveToFirst())past=c.getString(0);
                    }
                    boolean restored=removed.contains(f.sha);
                    if(restored)db.execSQL("INSERT OR REPLACE INTO restored_deletions VALUES(?,?)",
                        new Object[]{f.sha,deletionVersions.get(f.sha)});
                    states.put(f,classify(f,past,false,restored));
                }
                changed++;
            }
            check();
            db.setTransactionSuccessful();
        }finally{db.endTransaction();}
        return changed;
    }
    private void applyExclusion(List<Photo> batch,boolean ignoring){
        if(busy)return;
        setBusy(true);
        worker.execute(()->{
            try{
                snapshot();
                if(partial){post(()->{setBusy(false);summary();});return;}
                Map<Photo,String> states=new LinkedHashMap<>();
                int changed=writeExclusions(batch,ignoring,states);
                int count=changed,skipped=batch.size()-changed;
                post(()->{
                    for(Map.Entry<Photo,String> e:states.entrySet()){
                        Photo f=e.getKey();f.state=e.getValue();f.selected=false;
                    }
                    resort();setBusy(false);summary();
                    toast((ignoring?"Исключено: ":"Возвращено: ")+count+
                        (skipped>0?" · Недоступно: "+skipped:""));
                });
            }catch(Exception e){post(()->{setBusy(false);summary();toast("Не удалось изменить исключения. Проверьте связь и повторите сверку.");});}
        });
    }
    private void showStatus(String message){
        status.setText(message);
        status.setVisibility(message.isEmpty()?View.GONE:View.VISIBLE);
    }
    private void summary(){
        int errors=0;
        for(Photo f:entries)if(ERROR.equals(f.state))errors++;
        boolean limited=!fullMedia();
        showStatus(((limited?"Доступна только часть медиатеки.\n":"")+
            (partial?INDEX_WAIT+"\n":"")+
            (errors>0?"Ошибок: "+errors+"\n":"")+
            (entries.isEmpty()?(limited?"Проверьте доступ к выбранным папкам.":"Выберите папки с фото и видео."):
            (visibleFiles.isEmpty()?"Нет файлов в этом разделе":""))).trim());
        updateActions();
    }
    // Exclusions follow content, so copies of selected files must stay protected.
    private List<Photo> remainingFiles(List<Photo> batch){
        Set<String> selectedHashes=new HashSet<>();
        for(Photo f:batch)selectedHashes.add(f.sha);
        List<Photo> remaining=new ArrayList<>();
        for(Photo f:entries){
            if(!f.selected&&uploadable(f)&&!selectedHashes.contains(f.sha))remaining.add(f);
        }
        return remaining;
    }
    static String fileCount(int n){
        int last=n%10;
        return n+" "+(n%100>=11&&n%100<=14?"файлов":last==1?"файл":last>=2&&last<=4?"файла":"файлов");
    }
    private void confirm(boolean excludeOthers){
        if(busy||partial||pcState!=PcState.READY)return;
        List<Photo> batch=new ArrayList<>();
        for(Photo f:visibleFiles)if(f.selected&&uploadable(f))batch.add(f);
        if(batch.isEmpty())return;
        List<Photo> remaining=excludeOthers?remainingFiles(batch):Collections.emptyList();
        if(excludeOthers&&remaining.isEmpty()){
            toast("Других файлов для исключения нет. Используйте «Загрузить».");
            return;
        }
        PhotoDialog dialog=new PhotoDialog(this).setTitle("Загрузить "+fileCount(batch.size())+"?");
        String note=excludeOthers?"Сначала исключим "+fileCount(remaining.size())+
            ", включая скрытые фильтром. На телефоне всё останется.":"";
        if(!granted("ACCESS_MEDIA_LOCATION"))note+="\nAndroid может скрыть GPS.";
        if(!note.isEmpty())dialog.setMessage(note.trim());
        dialog
            .setPositiveButton(excludeOthers?"Исключить и загрузить":"Загрузить",(d,i)->upload(batch,remaining)).setNegativeButton("Отмена",null).show();
    }
    static String byteSize(long n){
        if(n>=1000000000000L)return String.format(new Locale("ru"),"%.2f ТБ",n/1e12);
        if(n>=1000000000L)return String.format(new Locale("ru"),"%.2f ГБ",n/1e9);
        if(n>=1000000L)return String.format(new Locale("ru"),"%.1f МБ",n/1e6);
        if(n>=1000L)return String.format(new Locale("ru"),"%.1f КБ",n/1e3);
        return n+" Б";
    }
    static String eta(double sec){
        if(sec<60)return Math.max(1,(long)Math.ceil(sec))+" с";
        if(sec<3600)return (long)Math.ceil(sec/60)+" мин";
        return (long)(sec/3600)+" ч "+(long)Math.ceil(sec%3600/60)+" мин";
    }
    private final class UploadProgress {
        long total,completed,lastRender;
        int ordinal, count;
        final ArrayDeque<long[]> samples=new ArrayDeque<>();
        UploadProgress(List<Photo> batch){count=batch.size();for(Photo f:batch)total+=f.size;}
        void render(long current,String label,boolean checking,boolean force){
            long now=SystemClock.elapsedRealtime(),sent=completed+current;
            if(checking)samples.clear();
            if(!checking){
                if(samples.isEmpty()||samples.peekLast()[1]!=sent)samples.add(new long[]{now,sent});
                while(samples.size()>2&&now-samples.peekFirst()[0]>12000)samples.removeFirst();
            }
            if(!force&&now-lastRender<200)return;
            lastRender=now;
            long[] first=samples.peekFirst(),last=samples.peekLast();
            double elapsed=first==null||last==null?0:(last[0]-first[0])/1000.0;
            double speed=elapsed>=0.3?Math.max(0,(last[1]-first[1])/elapsed):0;
            long left=Math.max(0,total-sent);
            int pct=total==0?1000:(int)Math.min(1000,sent*1000.0/total);
            String bitrate=speed<=0||checking?"—":String.format(new Locale("ru"),"%.1f %s",
                speed*8/(speed*8>=1e6?1e6:1e3),speed*8>=1e6?"Мбит/с":"кбит/с");
            String volume="Передано "+byteSize(sent)+" из "+byteSize(total);
            String stats=checking?volume+"\nСервер проверяет целостность файла.":
                volume+(left==0?"":speed>0?"\n"+bitrate+" · осталось ≈ "+eta(left/speed):"\nОжидаем подтверждения передачи данных…");
            String caption=checking?"Вычисляется хэш SHA-256 копии на ПК · "+label:"Передача и расчёт SHA-256 · "+label;
            String event=(checking?"verify:":"send:")+pct/10+":"+ordinal+":"+count+":"+sent+":"+total+":"+Math.round(speed);
            post(()->{
                events.send(event);
                uploadBar.setProgress(pct);uploadStats.setText(stats);showStatus(caption);});
        }
        void skip(long bytes){total=Math.max(completed,total-bytes);}
        void complete(long bytes){completed+=bytes;}
    }
    private boolean restoredDeletion(String sha){
        String version=deletionVersions.get(sha);
        if(version==null)return false;
        try(Cursor c=db.rawQuery("SELECT version FROM restored_deletions WHERE sha=?",new String[]{sha})){
            return c.moveToFirst()&&version.equals(c.getString(0));
        }
    }
    private final ShareActivity.UploadEvents events = new ShareActivity.UploadEvents(this);
    private int confirmed, omitted, failed;
    private void endUpload(){
        stopUpload.setVisibility(View.GONE);
        uploadBar.setVisibility(View.GONE);uploadStats.setVisibility(View.GONE);
        resort();setBusy(false);summary();
    }
    private static final class PendingVerification {
        final Photo photo;
        final Future<Void> result;
        PendingVerification(Photo photo,Future<Void> result){this.photo=photo;this.result=result;}
    }
    private void markUploaded(Photo f){
        known.add(f.sha);
        remember(f.sha,OK);
        db.delete("restored_deletions","sha=?",new String[]{f.sha});
        db.execSQL("UPDATE files SET status=? WHERE uri=? AND sha=?",new Object[]{OK,f.uri.toString(),f.sha});
        post(()->{f.state=OK;f.selected=false;refreshViews();});
    }
    private Exception uploadFailure(Photo f,Exception error){
        post(()->failed++);
        PcState current=readPcState();
        post(()->{
            pcState=current;
            if(current==PcState.READY){f.state=ERROR;refreshViews();}
        });
        return current==PcState.READY?error:new Problem(pcLabel(current)+". Повторите загрузку после восстановления связи.");
    }
    private void awaitVerification(PendingVerification pending)throws Exception{
        try{
            pending.result.get();
        }catch(ExecutionException e){
            Throwable cause=e.getCause();
            throw uploadFailure(pending.photo,cause instanceof Exception?(Exception)cause:new IOException(cause));
        }
        markUploaded(pending.photo);
        post(()->confirmed++);
    }
    private void finishTransfer(String path)throws Exception{
        boolean finished=false;
        try{
            finished=request(path+"finish",new JSONObject(),-1).getBoolean("ok");
            if(!finished)throw new IOException();
        }finally{
            if(!finished&&!closed)try{request(path+"cancel",new JSONObject(),-1);}catch(Exception ignored){}
        }
    }
    private int excludeBeforeUpload(List<Photo> remaining)throws IOException{
        if(remaining.isEmpty())return 0;
        Map<Photo,String> states=new LinkedHashMap<>();
        int count=writeExclusions(remaining,true,states);
        post(()->{
            for(Map.Entry<Photo,String> e:states.entrySet()){
                Photo f=e.getKey();
                f.state=e.getValue();
                f.selected=false;
            }
            resort();
            showStatus("Исключено: "+count+". Проверяем подключение к ПК…");
        });
        return count;
    }
    private void upload(List<Photo> batch,List<Photo> remaining){
        if(busy||closed||partial||batch.isEmpty())return;
        setBusy(true);
        confirmed=omitted=failed=0;
        events.send("start");
        stopUpload.setVisibility(View.VISIBLE);
        sendAndExclude.setVisibility(View.GONE);
        uploadBar.setProgress(0);uploadBar.setVisibility(View.VISIBLE);uploadStats.setVisibility(View.VISIBLE);send.setVisibility(View.GONE);
        uploadStats.setText("");
        showStatus(remaining.isEmpty()?"Проверяем подключение к ПК…":"Сохраняем исключения…");
        worker.execute(()->{
            // Commit the confirmed selection locally before any network request.
            int localCount;
            try{
                localCount=excludeBeforeUpload(remaining);
            }catch(Exception e){
                post(()->{
                    events.send("stop:0:0:1");
                    endUpload();
                    showStatus("Не удалось сохранить исключения. Загрузка не начата.");
                });
                return;
            }
            if(closed)return;
            String saved=localCount>0?"Исключено: "+localCount+". ":"";
            UploadProgress progress=new UploadProgress(batch);
            ExecutorService verifier=Executors.newSingleThreadExecutor();
            ArrayDeque<PendingVerification> pending=new ArrayDeque<>();
            int skipped=0;
            Exception failure=null;
            try{
                PcState ready=readPcState();
                if(ready!=PcState.READY){
                    post(()->{pcState=ready;events.send("stop:0:0:0");endUpload();showStatus(saved+pcLabel(ready)+". Загрузка не начата.");});
                    return;
                }
                post(()->showStatus("Получаем индекс сервера…"));
                snapshot();
                if(partial)throw new Problem(INDEX_WAIT);
                int n=0;
                for(Photo f:batch){
                    check();
                    // Consume completed confirmations without delaying transmission.
                    while(!pending.isEmpty()&&pending.peekFirst().result.isDone())
                        awaitVerification(pending.removeFirst());
                    progress.ordinal=++n;
                    String label="файл "+n+"/"+batch.size()+" · "+f.name;
                    if(serverHidden.contains(f.sha)||(!known.contains(f.sha)&&removed.contains(f.sha)&&!restoredDeletion(f.sha))){
                        String state=serverHidden.contains(f.sha)?SERVER_IGNORE:IGNORE;
                        skipped++;post(()->omitted++);progress.skip(f.size);
                        post(()->{f.state=state;f.selected=false;refreshViews();});
                        continue;
                    }
                    if(known.contains(f.sha)){
                        progress.skip(f.size);post(()->omitted++);markUploaded(f);
                        continue;
                    }
                    post(()->showStatus("Проверяем имя файла на сервере · "+label));
                    String path;
                    try{path=transfer(f,progress,label);}
                    catch(Exception e){throw uploadFailure(f,e);}
                    progress.complete(f.size);
                    // The verification executor owns this path from now on.
                    pending.addLast(new PendingVerification(f,verifier.submit(()->{finishTransfer(path);return null;})));
                    if(pending.size()>=4){
                        progress.render(0,pending.peekFirst().photo.name,true,true);
                        awaitVerification(pending.removeFirst());
                    }
                }
            }catch(Exception e){failure=e;}
            finally{
                // Even if a later transfer fails, settle earlier confirmations.
                while(!pending.isEmpty()&&!closed){
                    progress.render(0,pending.peekFirst().photo.name,true,true);
                    try{awaitVerification(pending.removeFirst());}
                    catch(Exception e){if(failure==null)failure=e;}
                }
                verifier.shutdownNow();
            }
            if(closed)return;
            int excludedCount=skipped;
            Exception error=failure;
            post(()->{
                events.send((error==null?"done:":"stop:")+confirmed+":"+omitted+":"+(error==null?0:Math.max(1,failed)));
                endUpload();
                if(error!=null){
                    showStatus(saved+(error instanceof Problem?error.getMessage():
                        "Загрузка остановлена. Проверьте связь и повторите сверку."));
                }else toast(saved+(excludedCount==0?"Загрузка завершена":
                    "Загрузка завершена. Исключено на сервере: "+excludedCount));
            });
        });
    }
    private String transfer(Photo f,UploadProgress progress,String label)throws Exception{
        JSONObject meta=new JSONObject().put("name",f.name).put("folder",f.target)
            .put("size",f.size).put("mtime",f.mtime);
        JSONObject inspect=new JSONObject().put("folder",f.target).put("files",new JSONArray().put(meta));
        if(!"new".equals(request("upload/check",inspect,-1).getJSONArray("results").getJSONObject(0).getString("status"))){
            int pos=f.name.lastIndexOf('.');
            meta.put("name",f.name.substring(0,pos)+"-"+f.sha.substring(0,12)+f.name.substring(pos));
        }
        post(()->showStatus("Подготавливаем запись на ПК · "+label));
        String id=request("upload/start",meta,-1).getString("id");
        if(!id.matches("[0-9a-f]{32}"))throw new IOException();
        String path="upload/"+id+"/";
        boolean handedOff=false;
        try(InputStream in=open(f)){
            MessageDigest hash=digest();
            long offset=0;
            progress.render(0,label,false,true);
            byte[] buf=new byte[2097152];
            while(offset<f.size){
                int len=(int)Math.min(buf.length,f.size-offset);
                for(int at=0;at<len;){
                    check();
                    int n=in.read(buf,at,len-at);
                    if(n<=0)throw new EOFException();
                    at+=n;
                }
                hash.update(buf,0,len);
                Runnable slowChunk=()->{
                    if(!closed&&busy){
                        showStatus("Ждём ответ сервера · "+label);
                        uploadStats.setText("Передача блока ещё не подтверждена. Проверьте соединение, если ожидание затянется.");
                    }
                };
                ui.postDelayed(slowChunk,8000);
                long next;
                try{
                    next=request(path+"chunk",len==buf.length?buf:Arrays.copyOf(buf,len),offset).getLong("offset");
                }finally{ui.removeCallbacks(slowChunk);}
                if(next!=offset+len)throw new IOException();
                offset=next;
                progress.render(offset,label,false,false);
            }
            if(in.read()!=-1||!hex(hash.digest()).equals(f.sha)){
                db.delete("files","uri=?",new String[]{f.uri.toString()});
                throw new Problem("Файл изменился. Повторите сверку.");
            }
            // All bytes and the original local hash are confirmed; server
            // verification is handed to the independent finish executor.
            handedOff=true;
            return path;
        }finally{
            if(!handedOff&&!closed)try{request(path+"cancel",new JSONObject(),-1);}catch(Exception ignored){}
        }
    }
    private static String sessionCookie(){
        String value=android.webkit.CookieManager.getInstance().getCookie(ShareActivity.HOME);
        if(value!=null)for(String part:value.split(";")){
            String pair=part.trim();
            if(pair.startsWith("__Host-pc_sess=")||pair.startsWith("pc_sess="))return pair;
        }
        return null;
    }
    private void check()throws IOException{
        if(closed||(deadline>0 && SystemClock.elapsedRealtime()>=deadline)||Thread.currentThread().isInterrupted())throw new InterruptedIOException();
    }
    private static class Problem extends IOException {Problem(String message){super(message);}}
    private JSONObject request(String path,Object body,long offset)throws Exception{
        check();
        if(!cookie.equals(sessionCookie())){
            post(this::lock);
            throw new InterruptedIOException();
        }
        HttpURLConnection c=(HttpURLConnection)new URL(ShareActivity.HOME+"api/"+path).openConnection();
        connections.add(c);
        try{
            check();
            c.setInstanceFollowRedirects(false);c.setUseCaches(false);
            boolean readiness=path.equals("upload/folders");
            c.setConnectTimeout(readiness?5000:12000);
            c.setReadTimeout(readiness?10000:path.endsWith("/finish")?3600000:90000);
            c.setRequestProperty("Cookie",cookie);
            c.setRequestProperty("X-Requested-With","photocloud");
            c.setRequestProperty("X-Poll","1");
            if(body!=null){
                c.setDoOutput(true);c.setRequestMethod("POST");
                byte[] bytes=body instanceof byte[]?(byte[])body:body.toString().getBytes("UTF-8");
                c.setRequestProperty("Content-Type",offset>=0?"application/octet-stream":"application/json");
                if(offset>=0)c.setRequestProperty("X-Upload-Offset",Long.toString(offset));
                c.setFixedLengthStreamingMode(bytes.length);
                try(OutputStream out=c.getOutputStream()){out.write(bytes);}
            }
            int code=c.getResponseCode();
            if(code==401||code==403){post(this::lock);throw new IOException();}
            if(code!=200){
                if(code==409)throw new Problem("ПК недоступен или файл уже существует. Повторите сверку.");
                if(code==400)throw new Problem("Проверьте имя и папку назначения.");
                throw new IOException();
            }
            try(InputStream in=c.getInputStream()){
                ByteArrayOutputStream data=new ByteArrayOutputStream();
                byte[] buf=new byte[16384];int n;
                while((n=in.read(buf))!=-1){
                    check();
                    if(data.size()+n>32*1024*1024)throw new IOException();
                    data.write(buf,0,n);
                }
                return new JSONObject(data.toString("UTF-8"));
            }
        }finally{connections.remove(c);c.disconnect();}
    }
    private class ViewMode extends ImageButton {
        final Paint paint=new Paint(Paint.ANTI_ALIAS_FLAG);
        ViewMode(){super(SyncActivity.this);setBackgroundResource(R.drawable.pc_secondary);setBackgroundTintList(null);}
        @Override protected void onDraw(Canvas c){
            super.onDraw(c);
            c.save();c.translate(getWidth()/2f-dp(12),getHeight()/2f-dp(12));
            c.scale(dp(24)/24f,dp(24)/24f);
            paint.setColor(getColor(R.color.pc_accent));paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeWidth(1.8f);paint.setStrokeCap(Paint.Cap.ROUND);
            if(gridMode){
                for(int y=4;y<=20;y+=8){c.drawRect(2,y-2,6,y+2,paint);c.drawLine(10,y,22,y,paint);}
            }else{
                for(int y=2;y<=14;y+=12)for(int x=2;x<=14;x+=12)c.drawRoundRect(x,y,x+8,y+8,1,1,paint);
            }
            c.restore();
        }
    }
    private void bindPreview(ImageView image,Photo f,int pixels){
        if(image.getTag()==f)return;
        image.animate().cancel();image.setAlpha(1f);image.setTag(f);image.setImageDrawable(null);
        previews.execute(()->{
            if(closed)return;
            try{
                Bitmap bmp=getContentResolver().loadThumbnail(f.uri,new Size(pixels,pixels),null);
                post(()->{if(image.getTag()!=f)return;
                    image.setImageBitmap(bmp);
                    if(android.animation.ValueAnimator.areAnimatorsEnabled()){
                        image.setAlpha(0f);image.animate().alpha(1f).setDuration(180).start();
                    }});
            }catch(Exception ignored){}
        });
    }
    private CheckBox mediaCheck(){
        CheckBox box=new CheckBox(this);
        box.setClickable(false);box.setFocusable(false);
        box.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        return box;
    }
    private void bindSelection(View view,CheckBox box,Photo f){
        boolean enabled=!busy&&selectable(f);
        box.setEnabled(enabled);box.setChecked(f.selected);
        view.setContentDescription(f.name+", "+f.state+", "+(f.selected?"Выбрано":"Не выбрано"));
        view.setOnClickListener(v->{
            if(!busy&&selectable(f)){
                cancelUndo();
                f.selected=!f.selected;box.setChecked(f.selected);
                v.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK);
                v.setContentDescription(f.name+", "+f.state+", "+(f.selected?"Выбрано":"Не выбрано"));
                summary();
            }
        });
    }
    // Same thresholds as app.js: 450 ms, 10 dp movement, 15% inner hit area,
    // sampled every 1/6 tile, 70 dp edge zone with up to 24 dp/frame scrolling.
    private final class SelectionSurface extends FrameLayout {
        float downX,downY,lastX,lastY;
        boolean pending,dragging,add;
        int pointer=-1;
        Photo anchor,lastHit;
        final Map<Photo,Boolean> originalSelection=new IdentityHashMap<>();
        final Set<Photo> applied=Collections.newSetFromMap(new IdentityHashMap<Photo,Boolean>());
        final Runnable hold=()->beginDrag();
        final Runnable edge=()->autoScroll();
        SelectionSurface(){super(SyncActivity.this);}
        AbsListView active(){return gridMode?grid:list;}
        View hit(float x,float y,boolean inner){
            AbsListView a=active();
            if(a==null||x<0||x>=getWidth()||y<header.getBottom()+header.getTranslationY()||y>=getHeight())return null;
            for(int i=0;i<a.getChildCount();i++){
                View v=a.getChildAt(i);
                float left=v.getLeft()+a.getLeft(),top=v.getTop()+a.getTop();
                float m=inner?Math.min(v.getWidth(),v.getHeight())*.15f:0;
                if(x>left+m&&x<left+v.getWidth()-m&&y>top+m&&y<top+v.getHeight()-m)return v;
            }
            return null;
        }
        Photo photo(View v){
            if(v==null)return null;
            int p=active().getPositionForView(v);
            return p>=0&&p<visibleFiles.size()?visibleFiles.get(p):null;
        }
        void mark(View v){
            Photo f=photo(v);
            // Do not count consecutive samples inside the same tile, including
            // the neutral 15% margins. Re-entering after another tile counts once.
            if(f==null||f==lastHit)return;
            lastHit=f;
            if(!selectable(f))return;
            if(!originalSelection.containsKey(f))originalSelection.put(f,f.selected);
            boolean next;
            if(applied.remove(f))next=originalSelection.get(f);
            else{applied.add(f);next=add;}
            if(f.selected==next)return;
            f.selected=next;
            CheckBox box=v instanceof MediaTile?((MediaTile)v).box:(CheckBox)((LinearLayout)v).getChildAt(3);
            box.setChecked(next);
            v.setContentDescription(f.name+", "+f.state+", "+(next?"Выбрано":"Не выбрано"));
        }
        void beginDrag(){
            if(!pending||busy||closed||anchor==null)return;
            View v=hit(downX,downY,false);
            if(photo(v)!=anchor){pending=false;return;}
            cancelUndo();
            pending=false;dragging=true;add=!anchor.selected;
            lastHit=null;originalSelection.clear();applied.clear();
            MotionEvent cancel=MotionEvent.obtain(SystemClock.uptimeMillis(),SystemClock.uptimeMillis(),MotionEvent.ACTION_CANCEL,downX,downY,0);
            super.dispatchTouchEvent(cancel);cancel.recycle();
            getParent().requestDisallowInterceptTouchEvent(true);
            mark(v);lastX=downX;lastY=downY;
            performHapticFeedback(HapticFeedbackConstants.LONG_PRESS);
            updateActions();postOnAnimation(edge);
        }
        void sweep(float x,float y){
            AbsListView a=active();
            int h=a.getChildCount()>0?a.getChildAt(0).getHeight():dp(60);
            int steps=Math.max(1,(int)Math.ceil(Math.hypot(x-lastX,y-lastY)/Math.max(dp(4),h/6f)));
            for(int i=1;i<=steps;i++)mark(hit(lastX+(x-lastX)*i/steps,lastY+(y-lastY)*i/steps,true));
            lastX=x;lastY=y;updateActions();
        }
        void autoScroll(){
            if(!dragging)return;
            int zone=dp(70),dy=0;
            float upper=header.getBottom()+header.getTranslationY()+zone;
            if(lastY<upper)dy=-(int)Math.ceil((upper-lastY)/4);
            else if(lastY>getHeight()-zone)dy=(int)Math.ceil((lastY-getHeight()+zone)/4);
            dy=Math.max(-dp(24),Math.min(dp(24),dy));
            AbsListView a=active();
            if(dy!=0&&a.canScrollVertically(dy)){
                float x=lastX,y=lastY;
                a.scrollListBy(dy);
                lastY=y-dy;sweep(x,y);
            }
            postOnAnimation(edge);
        }
        void cancelGesture(){
            removeCallbacks(hold);removeCallbacks(edge);
            pending=false;dragging=false;pointer=-1;anchor=null;lastHit=null;
            originalSelection.clear();applied.clear();
        }
        @Override public boolean dispatchTouchEvent(MotionEvent e){
            int action=e.getActionMasked();
            if(action==MotionEvent.ACTION_DOWN){
                cancelGesture();
                pointer=e.getPointerId(0);downX=e.getX();downY=e.getY();
                anchor=photo(hit(downX,downY,false));
                if(!busy&&anchor!=null&&selectable(anchor)){pending=true;postDelayed(hold,450);}
            }else if(action==MotionEvent.ACTION_POINTER_DOWN){
                boolean was=dragging;cancelGesture();if(was)return true;
            }else if(action==MotionEvent.ACTION_MOVE){
                int i=e.findPointerIndex(pointer);
                if(i>=0){
                    float x=e.getX(i),y=e.getY(i);
                    if(pending&&Math.hypot(x-downX,y-downY)>dp(10)){pending=false;removeCallbacks(hold);}
                    if(dragging){sweep(x,y);return true;}
                }
            }else if(action==MotionEvent.ACTION_UP||action==MotionEvent.ACTION_CANCEL){
                boolean was=dragging;cancelGesture();
                if(was){refreshViews();summary();return true;}
            }
            return super.dispatchTouchEvent(e);
        }
    }
    private abstract class MediaAdapter extends BaseAdapter {
        public int getCount(){return visibleFiles.size();}
        public Photo getItem(int i){return visibleFiles.get(i);}
        public long getItemId(int i){return i;}
    }
    private class Rows extends MediaAdapter {
        public View getView(int i,View view,ViewGroup parent){
            Photo f=getItem(i);
            LinearLayout row;
            if(view==null){
                row=new LinearLayout(SyncActivity.this);
                row.setBaselineAligned(false);row.setGravity(Gravity.CENTER_VERTICAL);row.setBackgroundResource(R.drawable.pc_card);row.setPadding(dp(8),dp(8),dp(5),dp(8));
                ImageView thumb=new ImageView(SyncActivity.this);
                thumb.setBackgroundResource(R.drawable.pc_thumb);thumb.setClipToOutline(true);
                thumb.setScaleType(ImageView.ScaleType.CENTER_CROP);row.addView(thumb,dp(60),dp(60));
                TextView text=new TextView(SyncActivity.this);text.setPadding(dp(8),0,0,0);
                LinearLayout info=new LinearLayout(SyncActivity.this);
                info.setOrientation(LinearLayout.VERTICAL);
                text.setSingleLine(true);
                text.setEllipsize(android.text.TextUtils.TruncateAt.MIDDLE);
                info.addView(text,new LinearLayout.LayoutParams(-1,-2));
                TextView detail=new TextView(SyncActivity.this);
                detail.setTextSize(13);
                detail.setPadding(dp(8),dp(3),0,0);
                info.addView(detail);
                row.addView(info,new LinearLayout.LayoutParams(0,-2,1));
                row.addView(new Cloud(),dp(36),dp(36));
                row.addView(mediaCheck());
            }else row=(LinearLayout)view;
            bindPreview((ImageView)row.getChildAt(0),f,dp(60));
            LinearLayout info=(LinearLayout)row.getChildAt(1);
            ((TextView)info.getChildAt(0)).setText(f.name);
            ((TextView)info.getChildAt(1)).setText(dateLabel(f)+f.state+" · "+f.folder);
            Cloud cloud=(Cloud)row.getChildAt(2);cloud.state=f.state;cloud.invalidate();
            bindSelection(row,(CheckBox)row.getChildAt(3),f);
            return row;
        }
    }
    private class MediaTile extends LinearLayout {
        final ImageView thumb;
        final TextView label;
        final CheckBox box;
        final Cloud cloud;
        MediaTile(){
            super(SyncActivity.this);setOrientation(VERTICAL);
            FrameLayout square=new FrameLayout(getContext()){
                @Override protected void onMeasure(int w,int h){
                    super.onMeasure(w,MeasureSpec.makeMeasureSpec(MeasureSpec.getSize(w),MeasureSpec.EXACTLY));
                }
            };
            thumb=new ImageView(getContext());thumb.setScaleType(ImageView.ScaleType.CENTER_CROP);
            square.setBackgroundResource(R.drawable.pc_thumb);square.setClipToOutline(true);
            square.addView(thumb,new FrameLayout.LayoutParams(-1,-1));
            box=mediaCheck();
            box.setBackground(null);
            box.setGravity(Gravity.CENTER);
            box.setButtonTintList(new android.content.res.ColorStateList(
                new int[][]{new int[]{-android.R.attr.state_enabled},new int[]{android.R.attr.state_checked},new int[]{}},
                new int[]{0xff8b9096,0xffffb74d,0xffffffff}));
            FrameLayout.LayoutParams checkParams=new FrameLayout.LayoutParams(dp(40),dp(40),Gravity.TOP|Gravity.RIGHT);
            checkParams.setMargins(0,dp(4),dp(4),0);
            square.addView(box,checkParams);
            cloud=new Cloud();
            cloud.setBackgroundResource(R.drawable.pc_thumb);

            FrameLayout.LayoutParams cloudParams=new FrameLayout.LayoutParams(dp(28),dp(28),Gravity.TOP|Gravity.LEFT);
            cloudParams.setMargins(dp(5),dp(5),0,0);
            square.addView(cloud,cloudParams);
            addView(square,new LinearLayout.LayoutParams(-1,-2));
            label=new TextView(getContext());label.setPadding(0,dp(4),0,0);label.setTextSize(12);label.setSingleLine(true);
            label.setEllipsize(android.text.TextUtils.TruncateAt.MIDDLE);label.setGravity(Gravity.CENTER);
            addView(label,new LinearLayout.LayoutParams(-1,-2));
        }
        void bind(Photo f){
            bindPreview(thumb,f,dp(180));
            label.setText(f.name);
            thumb.setAlpha(OK.equals(f.state)||IGNORE.equals(f.state)||SERVER_IGNORE.equals(f.state)?0.55f:1f);
            cloud.state=f.state;cloud.invalidate();
            bindSelection(this,box,f);
        }
    }
    private class MediaTiles extends MediaAdapter {
        public View getView(int i,View view,ViewGroup parent){
            MediaTile tile=view==null?new MediaTile():(MediaTile)view;
            tile.bind(getItem(i));return tile;
        }
    }
    private class Cloud extends View {
        String state;
        final Paint paint=new Paint(Paint.ANTI_ALIAS_FLAG);
        Cloud(){super(SyncActivity.this);}
        @Override protected void onDraw(Canvas c){
            c.scale(getWidth()/32f,getHeight()/32f);
            paint.setStyle(Paint.Style.STROKE);paint.setStrokeWidth(1.8f);paint.setStrokeCap(Paint.Cap.ROUND);
            paint.setColor(getColor(OK.equals(state)?R.color.pc_success:NEW.equals(state)?R.color.pc_accent:ERROR.equals(state)?R.color.pc_error:R.color.pc_muted));
            Path p=new Path();p.moveTo(9,24);p.cubicTo(1,24,1,13,8,13);p.cubicTo(10,3,23,4,24,14);
            p.cubicTo(31,14,31,24,24,24);p.close();c.drawPath(p,paint);
            if(OK.equals(state)){c.drawLine(12,16,15,19,paint);c.drawLine(15,19,20,13,paint);}
            else if(NEW.equals(state)){c.drawLine(16,20,16,12,paint);c.drawLine(13,15,16,12,paint);c.drawLine(16,12,19,15,paint);}
            else if(ERROR.equals(state)||REVIEW.equals(state)||MISSING.equals(state)){
                c.drawLine(16,12,16,16,paint);c.drawPoint(16,20,paint);
            }else c.drawLine(7,6,25,27,paint);
        }
    }
    private void confirmStop(){
        if(closed||stopUpload.getVisibility()!=View.VISIBLE)return;
        new PhotoDialog(this).setTitle("Остановить загрузку?")
            .setMessage("Уже загруженные файлы сохранятся.")
            .setPositiveButton("Остановить",(d,i)->{
                if(stopUpload.getVisibility()==View.VISIBLE)lock();
            }).setNegativeButton("Продолжить",null).show();
    }
    void showExclusions(){
        if(closed||filter==3)return;
        cancelUndo();
        filter=3;
        filterButton.setText(FILTERS[filter]+" ▾");
        refreshViews();
        if(!busy)summary();
        (gridMode?grid:list).setSelection(0);
    }
    @Override protected void onNewIntent(Intent intent){
        super.onNewIntent(intent);
        if(intent.getBooleanExtra("excluded",false))showExclusions();
    }
    void openGallery(Channels.Tab target){
        // Reorder the existing task instead of destroying the worker or the selection.
        Intent gallery=new Intent(this,ShareActivity.class)
            .addFlags(Intent.FLAG_ACTIVITY_REORDER_TO_FRONT)
            .setAction(target==Channels.Tab.ALBUMS?ShareActivity.ALBUMS:ShareActivity.GALLERY);
        startActivity(gallery);
        Channels.animateTab(this);
    }
    private void leaveSync(){
        if(busy&&authenticated&&!closed){
            if(!moveTaskToBack(true))toast("Чтобы свернуть приложение, нажмите «Домой».");
            return;
        }
        finish();
    }
    @Override public void onBackPressed(){leaveSync();}
    @Override protected void onResume(){
        super.onResume();
        if((deadline>0 && SystemClock.elapsedRealtime()>=deadline)
                ||cookie==null||!cookie.equals(sessionCookie())){
            lock();return;
        }
        foreground=true;
        if(authenticated&&!busy){
            pcState=PcState.CHECKING;
            updateActions();
        }
        schedulePcPoll(0);
        scheduleIndexRetry();
    }
    @Override protected void onStop(){
        super.onStop();
        foreground=false;
        ui.removeCallbacks(indexRetry);
        ui.removeCallbacks(pcPoll);
        // Keep the existing screen and its state when the task is merely backgrounded.
    }
    @Override protected void onDestroy(){
        closed=true;
        if(selectionSurface!=null)selectionSurface.cancelGesture();
        ui.removeCallbacksAndMessages(null);
        for(HttpURLConnection c:connections)new Thread(c::disconnect).start();
        previews.shutdownNow();
        worker.execute(()->{if(db!=null)db.close();});
        worker.shutdown();
        events.send("stop:"+confirmed+":"+omitted+":"+failed);
        super.onDestroy();
    }
}
