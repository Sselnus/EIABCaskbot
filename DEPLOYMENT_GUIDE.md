# 🚀 Scholar Bot V2 Deployment Guide

This guide ensures your bot runs 24/7 on **Render** using **Supabase** for permanent storage.

---

### Step 1: Database Setup (Supabase)
1.  Go to **[Supabase](https://supabase.com)**.
2.  In your project, click the **Connect** button at the top.
3.  Copy the **URI connection string**.
4.  Go to **SQL Editor** (left bar) and run this to create your table:
    ```sql
    CREATE TABLE questions (
        id SERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        scholar_id BIGINT,
        parent_id INTEGER,
        question_text TEXT NOT NULL,
        answer_text TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TIMESTAMPTZ DEFAULT NOW(),
        answered_at TIMESTAMPTZ
    );
    CREATE INDEX idx_questions_status ON questions(status);
    ```

---

### Step 2: Deploy to Render
1.  Create a **New Web Service** on Render.
2.  Connect your GitHub repository.
3.  **Build Command**: `pip install -r requirements.txt`
4.  **Start Command**: `python main.py`
5.  **Environment Variables**:
    - `TELEGRAM_BOT_TOKEN`: Your bot token.
    - `ADMIN_GROUP_ID`: Your group ID.
    - `SCHOLARS_GROUP_ID`: Your group ID.
    - `PUBLIC_CHANNEL_ID`: Your channel ID.
    - `DATABASE_URL`: The Supabase URI you copied.
    - `PORT`: 10000

---

### Step 3: Keep Alive (UptimeRobot)
1.  Add a new **HTTP(s) Monitor**.
2.  **URL**: Your Render app URL (e.g., `https://bot-name.onrender.com`).
3.  **Interval**: 5 minutes.
