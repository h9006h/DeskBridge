package cn.local.deskbridge;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.net.Uri;
import android.net.wifi.WifiManager;
import android.os.Bundle;
import android.provider.OpenableColumns;
import android.text.InputType;
import android.text.Html;
import android.text.Spanned;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.Toast;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.*;
import java.util.concurrent.*;

public class MainActivity extends Activity {
    private static final long MAX_FILE = 512L*1024*1024;
    private static final int MAX_TEXT = 64*1024;
    private static final String USB_ENDPOINT = "http://127.0.0.1:18765";
    private final ExecutorService imports = Executors.newSingleThreadExecutor();
    private final ExecutorService controls = Executors.newSingleThreadExecutor();
    private long connectionVersion;
    private static final class Session {
        final String server, token, wifi;
        final long version;
        boolean richText;
        Session(String server, String token, String wifi, long version) {
            this.server=server; this.token=token; this.wifi=wifi; this.version=version;
        }
    }
    private synchronized Session session() { return new Session(server,token,wifi,connectionVersion); }
    private static final class StaleSession extends IOException {}
    private synchronized void requireCurrent(Session target) throws StaleSession {
        if (!alive || target.version!=connectionVersion) throw new StaleSession();
    }
    private final Map<String, JSONObject> candidates = new ConcurrentHashMap<>();
    private volatile boolean alive = true, visible;
    private volatile boolean autoSwitch = true, pairing;
    private volatile String status = "", error = "", endpoint = "", peer = "电脑";
    private volatile String server = "", token = "", wifi = "";
    private String device, saveId, filePickServer;
    private History history;
    private SharedPreferences prefs;
    private WebView web;
    private WifiManager.MulticastLock multicast;
    private long lastDiscovery, lastErrorLog;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = getSharedPreferences("connection", MODE_PRIVATE);
        autoSwitch = prefs.getBoolean("auto_switch", true);
        if (state != null) filePickServer = state.getString("file_pick_server");
        device = prefs.getString("device", UUID.randomUUID().toString());
        prefs.edit().putString("device", device).apply();
        server = prefs.getString("server", ""); token = prefs.getString("token", ""); wifi = prefs.getString("wifi", "");
        peer = prefs.getString("peer", "电脑"); history = new History(this);
        if (!server.isEmpty() && !token.isEmpty()) history.bindFirstComputer(server);
        rememberComputer();
        web = new WebView(this);
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setAllowFileAccess(false);
        web.getSettings().setAllowContentAccess(false);
        web.getSettings().setDomStorageEnabled(false);
        web.addJavascriptInterface(new Bridge(), "Native");
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) { return true; }
            @Override public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest req) {
                Uri uri = req.getUrl();
                if ("https".equals(uri.getScheme()) && "local.deskbridge".equals(uri.getHost()) && uri.getPath().startsWith("/thumb/")) {
                    try {
                        JSONObject row = history.find(uri.getLastPathSegment());
                        if (row != null && !row.optString("path").isEmpty() && row.optString("mime").startsWith("image/")) {
                            BitmapFactory.Options options = new BitmapFactory.Options(); options.inJustDecodeBounds = true;
                            BitmapFactory.decodeFile(row.getString("path"), options);
                            options.inSampleSize = 1;
                            while (Math.max(options.outWidth, options.outHeight)/options.inSampleSize > 720) options.inSampleSize *= 2;
                            options.inJustDecodeBounds = false;
                            Bitmap bitmap = BitmapFactory.decodeFile(row.getString("path"), options);
                            if (bitmap != null) {
                                ByteArrayOutputStream out = new ByteArrayOutputStream(); bitmap.compress(Bitmap.CompressFormat.PNG, 100, out); bitmap.recycle();
                                return new WebResourceResponse("image/png", null, new ByteArrayInputStream(out.toByteArray()));
                            }
                        }
                    } catch (Exception ignored) { }
                }
                if ("file".equals(uri.getScheme()) && uri.toString().equals("file:///android_asset/index.html")) return null;
                return new WebResourceResponse("text/plain", "UTF-8", new ByteArrayInputStream(new byte[0]));
            }
        });
        android.widget.FrameLayout container = new android.widget.FrameLayout(this);
        container.addView(web);
        container.setOnApplyWindowInsetsListener((v, insets) -> { v.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(), insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom()); return insets; });
        setContentView(container);
        web.loadUrl("file:///android_asset/index.html");
        WifiManager manager = (WifiManager)getApplicationContext().getSystemService(WIFI_SERVICE);
        if (manager != null) { multicast = manager.createMulticastLock("deskbridge-discovery"); multicast.setReferenceCounted(false); }
        new Thread(this::networkLoop, "transfer-loop").start();
        handleIntent(getIntent());
    }
    @Override protected void onResume() { super.onResume(); visible = true; if (multicast != null && !multicast.isHeld()) multicast.acquire(); }
    @Override protected void onPause() { super.onPause(); visible = false; if (multicast != null && multicast.isHeld()) multicast.release(); }
    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        state.putString("file_pick_server", filePickServer);
    }
    @Override protected void onDestroy() { alive = false; imports.shutdown(); controls.shutdown(); web.destroy(); super.onDestroy(); }
    @Override protected void onNewIntent(Intent intent) { super.onNewIntent(intent); setIntent(intent); handleIntent(intent); }

    private void handleIntent(Intent intent) {
        if (!Intent.ACTION_SEND.equals(intent.getAction()) && !Intent.ACTION_SEND_MULTIPLE.equals(intent.getAction())) return;
        ArrayList<Uri> uris = new ArrayList<>();
        if (Intent.ACTION_SEND_MULTIPLE.equals(intent.getAction())) {
            ArrayList<Uri> list = intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
            if (list != null) uris.addAll(list);
        } else {
            Uri uri = intent.getParcelableExtra(Intent.EXTRA_STREAM); if (uri != null) uris.add(uri);
        }
        if (uris.isEmpty() && intent.getClipData() != null) {
            ClipData clips = intent.getClipData();
            for (int i=0; i<clips.getItemCount(); i++) if (clips.getItemAt(i).getUri() != null) uris.add(clips.getItemAt(i).getUri());
        }
        CharSequence text = intent.getCharSequenceExtra(Intent.EXTRA_TEXT);
        String target = server;
        if (text != null && text.length() > 0) {
            String value = text.toString();
            String html = richText(text, intent.getStringExtra(Intent.EXTRA_HTML_TEXT));
            new AlertDialog.Builder(this).setTitle("发送文字").setMessage(value)
                .setPositiveButton("发送", (d,w)->queueText(value, html, target)).setNegativeButton("取消", null).show();
        }
        if (!uris.isEmpty()) new AlertDialog.Builder(this).setTitle("发送 " + uris.size() + " 个文件")
                .setPositiveButton("发送", (d,w)->importUris(uris, target)).setNegativeButton("取消", null).show();
        intent.setAction(Intent.ACTION_MAIN);
    }

    class Bridge {
        @JavascriptInterface public String state() {
            synchronized (MainActivity.this) {
            try {
                JSONArray list = new JSONArray();
                for (JSONObject value : candidates.values()) list.put(value);
                return new JSONObject().put("peer", peer).put("status", status).put("error", error)
                    .put("server", server).put("paired", !token.isEmpty()).put("candidates", list).put("messages", history.rows(server, false)).toString();
            } catch (Exception ex) { return "{}"; }
            }
        }
        @JavascriptInterface public boolean sendText(String text, String html, String expectedServer) {
            synchronized (MainActivity.this) {
                if (!server.equals(expectedServer)) return false;
                return queueText(text, html, expectedServer);
            }
        }
        @JavascriptInterface public void pick(String mime, String expectedServer) { runOnUiThread(()-> {
            if (!server.equals(expectedServer)) return;
            if (!"image/*".equals(mime) && !"video/*".equals(mime) && !"*/*".equals(mime)) return;
            filePickServer = expectedServer;
            Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT).setType(mime)
                .addCategory(Intent.CATEGORY_OPENABLE).putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
            startActivityForResult(intent, 10);
        }); }
        @JavascriptInterface public void connect() { runOnUiThread(()->connectionDialog()); }
        @JavascriptInterface public void computers() { controls.submit(()->computerDialog()); }
        @JavascriptInterface public void save(String id) { runOnUiThread(()->saveDialog(id)); }
        @JavascriptInterface public String paste() {
            ClipboardManager clipboard = (ClipboardManager)getSystemService(CLIPBOARD_SERVICE);
            ClipData clip = clipboard.getPrimaryClip();
            if (clip == null || clip.getItemCount() == 0) return "{}";
            ClipData.Item item = clip.getItemAt(0);
            CharSequence text = item.getText();
            try {
                return new JSONObject().put("text", text == null ? "" : text.toString())
                    .put("html", richText(text, item.getHtmlText())).toString();
            } catch (org.json.JSONException ex) { return "{}"; }
        }
        @JavascriptInterface public void copy(String text, String html) {
            runOnUiThread(()-> {
                ClipboardManager clipboard = (ClipboardManager)getSystemService(CLIPBOARD_SERVICE);
                clipboard.setPrimaryClip(html.isEmpty() ? ClipData.newPlainText("", text)
                                                        : ClipData.newHtmlText("", text, html));
            });
        }
    }

    private static String richText(CharSequence text, String html) {
        if (html != null && !html.isEmpty()) return html;
        if (text instanceof Spanned) return Html.toHtml((Spanned)text, Html.TO_HTML_PARAGRAPH_LINES_INDIVIDUAL);
        return "";
    }

    private synchronized boolean queueText(String text, String html, String target) {
        if (text.trim().isEmpty()) return false;
        if (text.getBytes(StandardCharsets.UTF_8).length > MAX_TEXT) { fail("文字不能超过 64 KB"); return false; }
        if (html.getBytes(StandardCharsets.UTF_8).length > MAX_TEXT) { fail("富文本格式不能超过 64 KB"); return false; }
        history.queue(target, "text", text, "", "", 0, "", "", html); error = "";
        return true;
    }
    private void importUris(List<Uri> uris, String target) {
        // 立即复制分享授权中的流，之后无需依赖原相册临时 URI 的有效期。
        imports.submit(()-> {
            for (Uri uri : uris) {
                File file = null;
                try {
                    if (!"content".equals(uri.getScheme())) throw new IOException("仅支持系统文件选择器或相册分享的文件");
                    String name = "文件"; long size = -1;
                    try (Cursor c = getContentResolver().query(uri, null, null, null, null)) {
                        if (c != null && c.moveToFirst()) {
                            int n=c.getColumnIndex(OpenableColumns.DISPLAY_NAME), s=c.getColumnIndex(OpenableColumns.SIZE);
                            if (n>=0) name=c.getString(n); if (s>=0 && !c.isNull(s)) size=c.getLong(s);
                        }
                    }
                    if (size > MAX_FILE) throw new IOException("单个文件不能超过 512 MB");
                    File folder = new File(getFilesDir(), "files"); folder.mkdirs();
                    file = new File(folder, UUID.randomUUID().toString());
                    MessageDigest sha = MessageDigest.getInstance("SHA-256"); long total=0;
                    try (InputStream in = getContentResolver().openInputStream(uri); OutputStream out = new FileOutputStream(file)) {
                        if (in == null) throw new IOException("无法读取文件");
                        byte[] buffer = new byte[65536]; int n;
                        while ((n=in.read(buffer))!=-1) { total+=n; if(total>MAX_FILE) throw new IOException("单个文件不能超过 512 MB"); out.write(buffer,0,n); sha.update(buffer,0,n); }
                    }
                    String mime=getContentResolver().getType(uri);
                    history.queue(target, "file", "", name, mime==null?"application/octet-stream":mime, total, file.getAbsolutePath(), hex(sha.digest()));
                    error="";
                } catch (Exception ex) { if(file!=null)file.delete(); fail("文件读取失败："+ex.getMessage()); }
            }
        });
    }
    private void saveDialog(String id) {
        try {
            JSONObject row = history.find(id);
            if (row == null || row.optString("path").isEmpty()) return;
            saveId=id;
            startActivityForResult(new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType(row.optString("mime", "application/octet-stream")).putExtra(Intent.EXTRA_TITLE, row.getString("name")), 11);
        } catch (Exception ex) { fail("无法保存："+ex.getMessage()); }
    }
    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request,result,data);
        if(request==10) {
            String target = filePickServer;
            filePickServer = null;
            if (result != RESULT_OK || data == null || target == null) return;
            List<Uri> list = new ArrayList<>();
            if(data.getClipData()!=null) for(int i=0;i<data.getClipData().getItemCount();i++) list.add(data.getClipData().getItemAt(i).getUri());
            else if(data.getData()!=null) list.add(data.getData());
            importUris(list, target);
        } else if(request==11 && result==RESULT_OK && data!=null && data.getData()!=null) {
            final String id=saveId; final Uri target=data.getData();
            imports.submit(()-> {
                try {
                    JSONObject row=history.find(id);
                    try(InputStream in=new FileInputStream(row.getString("path")); OutputStream out=getContentResolver().openOutputStream(target)) {
                        byte[] buffer=new byte[65536]; int n; while((n=in.read(buffer))!=-1)out.write(buffer,0,n);
                    }
                    runOnUiThread(()->Toast.makeText(this,"已保存",Toast.LENGTH_SHORT).show());
                } catch(Exception ex){fail("保存失败："+ex.getMessage());}
            });
        }
    }
    private void connectionDialog() {
        LinearLayout box=new LinearLayout(this); box.setOrientation(LinearLayout.VERTICAL); box.setPadding(48,12,48,0);
        EditText address=new EditText(this); address.setSingleLine(); address.setHint("电脑地址（留空自动发现）"); address.setText(wifi);
        EditText code=new EditText(this); code.setSingleLine(); code.setHint("电脑上的六位配对码"); code.setInputType(InputType.TYPE_CLASS_NUMBER);
        box.addView(address); box.addView(code);
        AlertDialog dialog=new AlertDialog.Builder(this).setTitle("连接电脑").setView(box).setPositiveButton("连接",null).setNegativeButton("取消",null).create();
        dialog.setOnShowListener(d->dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v->{
            String value=code.getText().toString().trim();
            if(!value.matches("[0-9]{6}")){code.setError("请输入六位配对码");return;}
            String host=address.getText().toString().trim();
            if(!host.isEmpty()&&!host.matches("[A-Za-z0-9.\\-]+(:[0-9]{1,5})?")){address.setError("请输入电脑的 IPv4 地址或主机名，可带端口");return;}
            dialog.dismiss(); imports.submit(()->pair(host,value));
        })); dialog.show();
    }
    // Connection credentials stay in app-private preferences, never in the WebView state.
    private void rememberComputer() {
        if (server.isEmpty()) return;
        try {
            JSONObject row = new JSONObject().put("name", peer).put("token", token).put("wifi", wifi);
            prefs.edit().putString("computer_" + server, row.toString()).apply();
        } catch (org.json.JSONException ignored) {}
    }
    private void computerDialog() {
        try {
            LinkedHashSet<String> ids = new LinkedHashSet<>();
            if (!server.isEmpty()) ids.add(server);
            for (String key : prefs.getAll().keySet())
                if (key.startsWith("computer_")) ids.add(key.substring(9));
            ids.addAll(history.servers());
            List<String> computers = new ArrayList<>(ids);
            String[] labels = new String[computers.size()];
            for (int i = 0; i < labels.length; i++) {
                String id = computers.get(i);
                JSONObject row = new JSONObject(prefs.getString("computer_" + id, "{}"));
                labels[i] = row.optString("name", "历史电脑") + " · " + id.substring(0, Math.min(8, id.length()))
                    + (id.equals(server) ? "（当前）" : "")
                    + (row.optString("token").isEmpty() ? "（需重新配对）" : "");
            }
            runOnUiThread(()->new AlertDialog.Builder(this).setTitle("选择电脑 · 可离线查看记录")
                .setItems(labels, (dialog, which)->controls.submit(()->selectComputer(computers.get(which))))
                .setPositiveButton("连接新电脑", (dialog, which)->connectionDialog())
                .setNeutralButton(autoSwitch ? "暂停自动切换" : "开启自动切换", (dialog, which)->toggleAutoSwitch())
                .setNegativeButton("取消", null).show());
        } catch (Exception ex) { fail("无法读取电脑列表"); }
    }
    private synchronized void selectComputer(String id) {
        try {
            selectComputer(id, savedComputer(id));
        } catch (Exception ex) { fail("无法切换电脑"); }
    }
    private JSONObject savedComputer(String id) throws org.json.JSONException {
        return new JSONObject(prefs.getString("computer_" + id, "{}"));
    }
    private void selectComputer(String id, JSONObject row) {
        connectionVersion++;
        server = id; peer = row.optString("name", "历史电脑");
        token = row.optString("token"); wifi = row.optString("wifi");
        endpoint = ""; status = "";
        error = token.isEmpty() ? "新消息可先存为待发送；重新配对后自动发送。" : "";
        prefs.edit().putString("server", server).putString("peer", peer)
            .putString("token", token).putString("wifi", wifi).apply();
    }
    private synchronized void toggleAutoSwitch() {
        autoSwitch = !autoSwitch;
        prefs.edit().putBoolean("auto_switch", autoSwitch).apply();
        Toast.makeText(this, autoSwitch ? "已开启自动切换" : "已暂停自动切换", Toast.LENGTH_SHORT).show();
    }
    private String normalize(String host){return "http://"+host+(host.contains(":")?"":":18765");}
    private void pair(String host,String code) {
        Session previous;
        synchronized(this) {
            pairing = true;
            previous = session();
        }
        try {
            discover();
            LinkedHashSet<String> urls=new LinkedHashSet<>();
            urls.add(USB_ENDPOINT);
            if(!host.isEmpty())urls.add(normalize(host));
            for(JSONObject row:candidates.values())urls.add(row.getString("url"));
            Exception last=new IOException("未发现电脑，请打开电脑端或输入电脑地址");
            for(String url:urls) {
                try {
                    requireCurrent(previous);
                    JSONObject body=new JSONObject().put("device",device).put("name",android.os.Build.MODEL).put("code",code);
                    JSONObject response=json(url,"/pair",body,"");
                    String next=response.getString("server");
                    synchronized(this) {
                    requireCurrent(previous);
                    connectionVersion++;
                    server=next;token=response.getString("token");peer=response.getString("name");
                    wifi=USB_ENDPOINT.equals(url) ? savedComputer(next).optString("wifi") : new URL(url).getAuthority();
                    prefs.edit().putString("server",server).putString("token",token).putString("peer",peer).putString("wifi",wifi).apply();
                    endpoint="";status="";rememberComputer();
                    history.bindFirstComputer(server);error="";return;
                    }
                } catch(StaleSession ex){return;} catch(Exception ex){last=ex;}
            }
            throw last;
        } catch(Exception ex){synchronized(this){if(previous.version==connectionVersion)fail("连接失败："+ex.getMessage());}}
        finally { pairing = false; }
    }
    private void discover() {
        try(DatagramSocket sock=new DatagramSocket()) {
            sock.setBroadcast(true);sock.setSoTimeout(160);
            Set<String> targets=new HashSet<>(); targets.add("255.255.255.255");
            Enumeration<NetworkInterface> interfaces=NetworkInterface.getNetworkInterfaces();
            while(interfaces.hasMoreElements())for(InterfaceAddress a:interfaces.nextElement().getInterfaceAddresses())if(a.getBroadcast()!=null)targets.add(a.getBroadcast().getHostAddress());
            byte[] bytes="DESKBRIDGE_DISCOVER_V1".getBytes(StandardCharsets.UTF_8);
            for(String target:targets)try{sock.send(new DatagramPacket(bytes,bytes.length,InetAddress.getByName(target),18766));}catch(Exception ignored){}
            long until=System.currentTimeMillis()+550;
            while(System.currentTimeMillis()<until){
                try{
                    DatagramPacket packet=new DatagramPacket(new byte[2048],2048);sock.receive(packet);
                    JSONObject row=new JSONObject(new String(packet.getData(),0,packet.getLength(),StandardCharsets.UTF_8));
                    if(row.getInt("port")!=18765)continue;
                    row.put("url","http://"+packet.getAddress().getHostAddress()+":18765"); candidates.put(row.getString("server"),row);
                }catch(SocketTimeoutException ignored){}
            }
        }catch(Exception ignored){}
    }
    private void networkLoop() {
        while(alive) {
            Session target=session();
            try {
                if(!visible){Thread.sleep(500);continue;}
                if(System.currentTimeMillis()-lastDiscovery>10000){discover();lastDiscovery=System.currentTimeMillis();}
                requireCurrent(target);
                String active=selectEndpoint(target);
                synchronized(this) {
                    requireCurrent(target);
                    endpoint=active;status=active.isEmpty()?"":active.contains("127.0.0.1")?"ADB":"Wi-Fi";
                }
                if(active.isEmpty()){Thread.sleep(500);continue;}
                // 网络 I/O 不占用界面锁，每轮固定电脑身份和凭据。
                Exception syncError = null;
                try { sync(active,target); }
                catch(StaleSession ex){throw ex;}
                catch(Exception ex){syncError=ex;}
                JSONArray pending=history.rows(target.server,true);
                for(int i=0;i<pending.length();i++) {
                    requireCurrent(target);
                    JSONObject row=pending.getJSONObject(i), response;
                    if(row.getString("kind").equals("text")) {
                        JSONObject body=new JSONObject().put("id",row.getString("id")).put("text",row.getString("text"));
                        if(target.richText&&!row.optString("html").isEmpty())body.put("html",row.getString("html"));
                        response=json(active,"/text",body,target.token);
                    } else response=upload(active,row,target);
                    synchronized(this){requireCurrent(target);history.accept(target.server,response,null);}
                }
                if(syncError!=null && pending.length()==0) throw syncError;
                sync(active,target);
                synchronized(this){requireCurrent(target);if(error.startsWith("传输未完成"))error="";}
                Thread.sleep(500);
            }catch(StaleSession ex){
                // 切换后丢弃旧请求的界面状态，下一轮使用新电脑。
            }catch(Exception ex){
                synchronized(this){if(target.version==connectionVersion){status="";fail("传输未完成，将自动重试："+ex.getMessage());}}
                try{Thread.sleep(500);}catch(InterruptedException ignored){}
            }
        }
    }
    private String selectEndpoint(Session target) throws Exception {
        JSONObject usb = probe(USB_ENDPOINT, target);
        if (usb != null) {
            String id = usb.optString("server");
            if (id.equals(target.server) && !target.token.isEmpty()) return useEndpoint(target, USB_ENDPOINT, usb);
            if (!id.equals(target.server) && autoSwitch && !pairing && !id.isEmpty()) {
                switchIfConnected(target, id, USB_ENDPOINT, savedComputer(id));
            }
        }
        if (!target.token.isEmpty()) {
            for (String url : wifiEndpoints(target.server, target.wifi)) {
                JSONObject info = probe(url, target);
                if (info != null && target.server.equals(info.optString("server"))) return useEndpoint(target, url, info);
            }
        }
        if (!autoSwitch || pairing) return "";
        // 已发现的电脑优先，其余保存过地址的电脑仍可在广播不可用时找到。
        Set<String> ids = new LinkedHashSet<>(new TreeSet<>(candidates.keySet()));
        for (String key : new TreeSet<>(prefs.getAll().keySet()))
            if (key.startsWith("computer_")) ids.add(key.substring(9));
        ids.remove(target.server);
        for (String id : ids) {
            if (!autoSwitch || pairing) break;
            JSONObject saved = savedComputer(id);
            if (saved.optString("token").isEmpty()) continue;
            for (String url : wifiEndpoints(id, saved.optString("wifi"))) {
                JSONObject info = probe(url, target);
                if (info != null && id.equals(info.optString("server"))) switchIfConnected(target, id, url, saved);
            }
        }
        return "";
    }
    private Set<String> wifiEndpoints(String id, String host) {
        Set<String> urls = new LinkedHashSet<>();
        if (!host.isEmpty()) urls.add(normalize(host));
        JSONObject candidate = candidates.get(id);
        if (candidate != null) urls.add(candidate.optString("url"));
        urls.remove(USB_ENDPOINT);
        return urls;
    }
    private JSONObject probe(String url, Session target) throws StaleSession {
        requireCurrent(target);
        try { return json(url, "/info", null, ""); }
        catch (Exception ignored) { return null; }
    }
    private void switchIfConnected(Session target, String id, String url, JSONObject saved) throws Exception {
        String credential = saved.optString("token");
        if (credential.isEmpty() || !autoSwitch || pairing) return;
        requireCurrent(target);
        try {
            // 请求空页验证配对凭据，不推进任何聊天的同步游标。
            json(url, "/messages?after=" + Long.MAX_VALUE, null, credential);
        } catch (Exception ignored) { return; }
        synchronized(this) {
            requireCurrent(target);
            if (!autoSwitch || pairing) return;
            if (!USB_ENDPOINT.equals(url)) saved.put("wifi", new URL(url).getAuthority());
            selectComputer(id, saved);
            rememberComputer();
        }
        throw new StaleSession();
    }
    private synchronized String useEndpoint(Session target, String url, JSONObject info) throws Exception {
        requireCurrent(target);
        target.richText = info.optBoolean("richText");
        String host = wifi;
        if (!USB_ENDPOINT.equals(url)) host = new URL(url).getAuthority();
        else {
            JSONObject lan = candidates.get(target.server);
            if (lan != null) host = new URL(lan.getString("url")).getAuthority();
        }
        if (!host.equals(wifi)) {
            wifi = host;
            prefs.edit().putString("wifi", wifi).apply();
            rememberComputer();
        }
        return url;
    }
    private void sync(String active,Session target)throws Exception {
        requireCurrent(target);
        long after=prefs.getLong("cursor_"+target.server,0);
        JSONObject response=json(active,"/messages?after="+after,null,target.token);
        JSONArray rows=response.getJSONArray("messages");
        for(int i=0;i<rows.length();i++) {
            requireCurrent(target);
            JSONObject row=rows.getJSONObject(i);String path=null;
            if(row.getString("kind").equals("file")&&row.getString("direction").equals("out")) {
                JSONObject old=history.find(row.getString("id"));
                if(old!=null&&new File(old.optString("path")).isFile())path=old.getString("path");
                else path=download(active,row,target);
            }
            synchronized(this){
                requireCurrent(target);
                history.accept(target.server,row,path);after=row.getLong("seq");
                prefs.edit().putLong("cursor_"+target.server,after).apply();
            }
        }
    }
    private HttpURLConnection connection(String url,String path,String auth)throws Exception {
        HttpURLConnection c=(HttpURLConnection)new URL(url+path).openConnection();
        c.setConnectTimeout(900);c.setReadTimeout(30000);c.setInstanceFollowRedirects(false);
        c.setRequestProperty("X-Transport", url.contains("127.0.0.1") ? "ADB" : "Wi-Fi");
        if(!auth.isEmpty())c.setRequestProperty("Authorization","Bearer "+auth);return c;
    }
    private JSONObject readJSON(HttpURLConnection c)throws Exception {
        int code=c.getResponseCode();
        InputStream stream=code>=400?c.getErrorStream():c.getInputStream();
        if(stream==null)throw new IOException("电脑返回 "+code);
        ByteArrayOutputStream out=new ByteArrayOutputStream();
        try(InputStream in=stream){byte[] buffer=new byte[8192];int n;while((n=in.read(buffer))!=-1){if(out.size()+n>2*1024*1024)throw new IOException("响应过大");out.write(buffer,0,n);}}
        JSONObject response=new JSONObject(out.toString("UTF-8"));
        if(code!=200)throw new IOException(response.optString("error","电脑返回 "+code));return response;
    }
    private JSONObject json(String url,String path,JSONObject body,String auth)throws Exception {
        HttpURLConnection c=connection(url,path,auth);
        c.setReadTimeout(1500);
        try{
            if(body!=null){byte[] bytes=body.toString().getBytes(StandardCharsets.UTF_8);c.setRequestMethod("POST");c.setDoOutput(true);c.setFixedLengthStreamingMode(bytes.length);c.setRequestProperty("Content-Type","application/json");try(OutputStream out=c.getOutputStream()){out.write(bytes);}}
            return readJSON(c);
        }finally{c.disconnect();}
    }
    private JSONObject upload(String url,JSONObject row,Session target)throws Exception {
        File file=new File(row.getString("path"));if(!file.isFile())throw new IOException("待发送文件不存在");
        HttpURLConnection c=connection(url,"/file",target.token);
        try{
            c.setRequestMethod("POST");c.setDoOutput(true);c.setFixedLengthStreamingMode(file.length());
            c.setRequestProperty("Content-Type","application/octet-stream");c.setRequestProperty("X-Message-Id",row.getString("id"));
            c.setRequestProperty("X-Filename",android.util.Base64.encodeToString(row.getString("name").getBytes(StandardCharsets.UTF_8),android.util.Base64.NO_WRAP));
            c.setRequestProperty("X-Mime",row.getString("mime"));c.setRequestProperty("X-SHA256",row.getString("sha256"));
            try(InputStream in=new FileInputStream(file);OutputStream out=c.getOutputStream()){byte[] buffer=new byte[65536];int n;while((n=in.read(buffer))!=-1){requireCurrent(target);out.write(buffer,0,n);}}
            return readJSON(c);
        }finally{c.disconnect();}
    }
    private String download(String url,JSONObject row,Session target)throws Exception {
        File folder=new File(getFilesDir(),"files");folder.mkdirs();
        File file=new File(folder,row.getString("id")),temp=new File(folder,row.getString("id")+".part");
        HttpURLConnection c=connection(url,"/file/"+row.getString("id"),target.token);
        try{
            if(c.getResponseCode()!=200)throw new IOException("文件下载失败");
            if(row.getLong("size")>MAX_FILE)throw new IOException("文件超过 512 MB");
            MessageDigest sha=MessageDigest.getInstance("SHA-256");long total=0;
            try(InputStream in=c.getInputStream();OutputStream out=new FileOutputStream(temp)){byte[] buffer=new byte[65536];int n;while((n=in.read(buffer))!=-1){requireCurrent(target);total+=n;if(total>MAX_FILE)throw new IOException("文件超过 512 MB");out.write(buffer,0,n);sha.update(buffer,0,n);}}
            if(total!=row.getLong("size")||!hex(sha.digest()).equals(row.getString("sha256")))throw new IOException("文件校验失败");
            if(!temp.renameTo(file))throw new IOException("无法保存接收文件");return file.getAbsolutePath();
        }finally{c.disconnect();temp.delete();}
    }
    private static String hex(byte[] bytes){StringBuilder out=new StringBuilder();for(byte b:bytes)out.append(String.format(Locale.US,"%02x",b&255));return out.toString();}
    private void fail(String message){if(!message.equals(error)||System.currentTimeMillis()-lastErrorLog>60000){android.util.Log.w("DeskBridge",message);lastErrorLog=System.currentTimeMillis();}error=message;}
}
