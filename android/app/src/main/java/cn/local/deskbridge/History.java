package cn.local.deskbridge;

import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.database.sqlite.SQLiteDatabase;
import android.database.sqlite.SQLiteOpenHelper;
import org.json.JSONArray;
import org.json.JSONObject;
import java.util.UUID;

class History extends SQLiteOpenHelper {
    private static final String CREATE_FIRST_COMPUTER =
        "CREATE TABLE first_computer(slot INTEGER PRIMARY KEY CHECK(slot=1), server TEXT NOT NULL)";

    History(Context context) { super(context, "history.db", null, 3); }
    public void onCreate(SQLiteDatabase db) {
        db.execSQL("CREATE TABLE messages(id TEXT PRIMARY KEY, server TEXT NOT NULL, seq INTEGER DEFAULT 0, direction TEXT, kind TEXT, text TEXT DEFAULT '', html TEXT NOT NULL DEFAULT '', name TEXT DEFAULT '', mime TEXT DEFAULT '', size INTEGER DEFAULT 0, path TEXT DEFAULT '', sha256 TEXT DEFAULT '', time REAL, status TEXT)");
        db.execSQL(CREATE_FIRST_COMPUTER);
    }
    public void onUpgrade(SQLiteDatabase db, int oldVersion, int newVersion) {
        if (oldVersion < 2) db.execSQL("ALTER TABLE messages ADD COLUMN html TEXT NOT NULL DEFAULT ''");
        if (oldVersion < 3) db.execSQL(CREATE_FIRST_COMPUTER);
    }
    synchronized void queue(String server, String kind, String text, String name, String mime, long size, String path, String sha) {
        queue(server, kind, text, name, mime, size, path, sha, "");
    }
    synchronized void queue(String server, String kind, String text, String name, String mime, long size, String path, String sha, String html) {
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            if (server.isEmpty()) {
                try (Cursor cursor = db.rawQuery("SELECT server FROM first_computer WHERE slot=1", null)) {
                    if (cursor.moveToFirst()) server = cursor.getString(0);
                }
            }
            ContentValues v = new ContentValues();
            v.put("id", UUID.randomUUID().toString()); v.put("server", server); v.put("direction", "out"); v.put("kind", kind);
            v.put("text", text); v.put("html", html); v.put("name", name); v.put("mime", mime); v.put("size", size); v.put("path", path);
            v.put("sha256", sha); v.put("time", System.currentTimeMillis()/1000.0); v.put("status", "pending");
            db.insertOrThrow("messages", null, v);
            db.setTransactionSuccessful();
        } finally { db.endTransaction(); }
    }
    synchronized void bindFirstComputer(String server) {
        SQLiteDatabase db = getWritableDatabase();
        db.beginTransaction();
        try {
            db.execSQL("INSERT OR IGNORE INTO first_computer(slot,server) VALUES(1,?)", new Object[]{server});
            db.execSQL("UPDATE messages SET server=(SELECT server FROM first_computer WHERE slot=1) "
                + "WHERE server='' AND status='pending'");
            db.setTransactionSuccessful();
        } finally { db.endTransaction(); }
    }
    synchronized JSONArray rows(String server, boolean pending) throws Exception {
        JSONArray result = new JSONArray();
        String where = pending ? "server=? AND status='pending'" : "server=?";
        String order = pending ? "time ASC LIMIT 20" : "time DESC LIMIT 300";
        try (Cursor cursor = getReadableDatabase().rawQuery("SELECT * FROM messages WHERE " + where + " ORDER BY " + order, new String[]{server})) {
            while (cursor.moveToNext()) {
                JSONObject row = new JSONObject();
                for (String col : cursor.getColumnNames()) {
                    int i = cursor.getColumnIndexOrThrow(col);
                    if (cursor.getType(i) == Cursor.FIELD_TYPE_INTEGER) row.put(col, cursor.getLong(i));
                    else if (cursor.getType(i) == Cursor.FIELD_TYPE_FLOAT) row.put(col, cursor.getDouble(i));
                    else row.put(col, cursor.getString(i));
                }
                result.put(row);
            }
        }
        return result;
    }
    synchronized JSONObject find(String id) throws Exception {
        try (Cursor cursor = getReadableDatabase().rawQuery("SELECT path,name,mime,html,server FROM messages WHERE id=?", new String[]{id})) {
            if (!cursor.moveToFirst()) return null;
            return new JSONObject().put("path", cursor.getString(0)).put("name", cursor.getString(1))
                .put("mime", cursor.getString(2)).put("html", cursor.getString(3)).put("server", cursor.getString(4));
        }
    }
    synchronized java.util.List<String> servers() {
        java.util.List<String> result = new java.util.ArrayList<>();
        try (Cursor cursor = getReadableDatabase().rawQuery(
                "SELECT DISTINCT server FROM messages WHERE server<>'' ORDER BY server", null)) {
            while (cursor.moveToNext()) result.add(cursor.getString(0));
        }
        return result;
    }
    synchronized void accept(String server, JSONObject row, String path) throws Exception {
        ContentValues v = new ContentValues();
        String id = row.getString("id");
        JSONObject old = find(id);
        if (old != null && !server.equals(old.getString("server"))) {
            throw new java.io.IOException("消息归属不匹配");
        }
        v.put("id", id); v.put("server", server); v.put("seq", row.getLong("seq"));
        v.put("direction", row.getString("direction").equals("in") ? "out" : "in");
        for (String key : new String[]{"kind","text","name","mime","sha256"}) v.put(key, row.optString(key));
        v.put("html", row.optString("html", old != null ? old.optString("html") : ""));
        v.put("size", row.optLong("size")); v.put("time", row.getDouble("time")); v.put("status", "sent");
        v.put("path", path != null ? path : old != null ? old.optString("path") : "");
        SQLiteDatabase db = getWritableDatabase();
        if (old == null) db.insertOrThrow("messages", null, v);
        else db.update("messages", v, "id=?", new String[]{id});
    }
}
