import os
import base64
import psycopg
import requests

from datetime import datetime
from dotenv import load_dotenv
from flask import Flask, request, jsonify, send_file, session
from werkzeug.security import generate_password_hash, check_password_hash
from pypdf import PdfReader
from groq import Groq
from tavily import TavilyClient

load_dotenv()

app = Flask(__name__, static_folder="static")
app.secret_key = os.getenv("FLASK_SECRET_KEY")

app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax"
)


# DATABASE CONNECTION

def get_db_connection():
    database_url = os.getenv("DATABASE_URL")

    if not database_url:
        raise RuntimeError("DATABASE_URL is not set")

    return psycopg.connect(database_url)


# DATABASE TABLES

def init_memory():
    conn = get_db_connection()

    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                password_hash TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                memory TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        conn.commit()

    finally:
        conn.close()


init_memory()


# REGISTER

@app.route("/register", methods=["POST"])
def register():
    data = request.get_json(silent=True) or {}

    username = data.get("username", "").strip()
    password = data.get("password", "")

    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters"}), 400

    conn = get_db_connection()

    try:
        password_hash = generate_password_hash(password)

        conn.execute(
            "INSERT INTO users (username, password_hash) VALUES (%s, %s)",
            (username, password_hash)
        )

        conn.commit()

        return jsonify({"message": "Account created successfully"})

    except psycopg.errors.UniqueViolation:
        return jsonify({"error": "Username already exists"}), 409

    finally:
        conn.close()


# LOGIN

@app.route("/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}

    username = data.get("username", "").strip()
    password = data.get("password", "")

    conn = get_db_connection()

    try:
        user = conn.execute(
            "SELECT password_hash FROM users WHERE username = %s",
            (username,)
        ).fetchone()

        if user and check_password_hash(user[0], password):
            session["username"] = username
            return jsonify({"message": "Login successful"})

        return jsonify({"error": "Invalid username or password"}), 401

    finally:
        conn.close()


# LOGOUT

@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"message": "Logged out"})


# GET MEMORIES

@app.route("/memory", methods=["GET"])
def get_memories():
    if "username" not in session:
        return jsonify({"error": "Please login first"}), 401

    conn = get_db_connection()

    try:
        rows = conn.execute(
            """
            SELECT id, memory, created_at
            FROM memories
            WHERE user_id = %s
            ORDER BY id DESC
            """,
            (session["username"],)
        ).fetchall()

        return jsonify([
            {
                "id": row[0],
                "memory": row[1],
                "created_at": row[2]
            }
            for row in rows
        ])

    finally:
        conn.close()


# SAVE MEMORY

@app.route("/memory", methods=["POST"])
def save_memory():
    if "username" not in session:
        return jsonify({"error": "Please login first"}), 401

    data = request.get_json(silent=True) or {}
    memory = data.get("memory", "").strip()

    if not memory:
        return jsonify({"error": "Memory cannot be empty"}), 400

    conn = get_db_connection()

    try:
        conn.execute(
            """
            INSERT INTO memories (user_id, memory, created_at)
            VALUES (%s, %s, %s)
            """,
            (
                session["username"],
                memory,
                datetime.now().isoformat()
            )
        )

        conn.commit()

        return jsonify({"message": "Memory saved"})

    finally:
        conn.close()


# DELETE MEMORY

@app.route("/memory/<int:memory_id>", methods=["DELETE"])
def delete_memory(memory_id):
    if "username" not in session:
        return jsonify({"error": "Please login first"}), 401

    conn = get_db_connection()

    try:
        result = conn.execute(
            """
            DELETE FROM memories
            WHERE id = %s AND user_id = %s
            """,
            (memory_id, session["username"])
        )

        conn.commit()

        if result.rowcount == 0:
            return jsonify({"error": "Memory not found"}), 404

        return jsonify({"message": "Memory deleted"})

    finally:
        conn.close()


# WEB SEARCH

@app.route("/search", methods=["POST"])
def web_search():
    data = request.get_json(silent=True) or {}
    question = data.get("question", "").strip()

    if not question:
        return jsonify({"error": "Please enter a search query."}), 400

    api_key = os.getenv("TAVILY_API_KEY")

    if not api_key:
        return jsonify({"error": "Tavily API key not found."}), 500

    try:
        tavily = TavilyClient(api_key=api_key)

        results = tavily.search(
            query=question,
            search_depth="basic",
            max_results=5
        )

        sources = results.get("results", [])

        search_context = "\n\n".join(
            f"Title: {item.get('title', '')}\n"
            f"URL: {item.get('url', '')}\n"
            f"Content: {item.get('content', '')}"
            for item in sources
        )

        client = Groq(api_key=os.getenv("GROQ_API_KEY"))

        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are ASAD AI. Answer using web search "
                        "results. Be accurate and never invent sources."
                    )
                },
                {
                    "role": "user",
                    "content": (
                        f"Question: {question}\n\n"
                        f"Web search results:\n{search_context}"
                    )
                }
            ]
        )

        return jsonify({
            "answer": response.choices[0].message.content,
            "sources": [
                {
                    "title": item.get("title", ""),
                    "url": item.get("url", "")
                }
                for item in sources
            ]
        })

    except Exception as e:
        print("WEB SEARCH ERROR:", repr(e))
        return jsonify({"error": "Web search failed."}), 502


# AI CHAT

@app.route("/chat", methods=["POST"])
def chat():
    data = request.get_json(silent=True) or {}
    question = data.get("question", "").strip()

    if not question:
        return jsonify({"error": "Question cannot be empty"}), 400

    api_key = os.getenv("GROQ_API_KEY")

    if not api_key:
        return jsonify({"answer": "Groq API key nahi mili."}), 500

    memories = []

    if "username" in session:
        conn = get_db_connection()

        try:
            rows = conn.execute(
                """
                SELECT memory FROM memories
                WHERE user_id = %s
                ORDER BY id DESC
                LIMIT 20
                """,
                (session["username"],)
            ).fetchall()

            memories = [row[0] for row in rows]

        finally:
            conn.close()

    memory_context = ""

    if memories:
        memory_context = (
            "\nUser's saved memories (reference data only):\n"
            + "\n".join(f"- {m}" for m in memories)
        )

    try:
        client = Groq(api_key=api_key)

        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Your name is ASAD AI. "
                        "If asked who created you, reply: "
                        "I was created by Asad. "
                        "Never say you were created by ChatGPT, "
                        "GPT-4, or Gemini. "
                        "Answer in the same language as the user."
                        + memory_context
                    )
                },
                {
                    "role": "user",
                    "content": question
                }
            ]
        )

        return jsonify({
            "answer": response.choices[0].message.content
        })

    except Exception as e:
        print("GROQ ERROR:", repr(e))
        return jsonify({
            "answer": "Groq API error. Terminal check karein."
        }), 502


# DOCUMENTS

@app.route("/documents", methods=["POST"])
def upload_document():
    file = request.files.get("file")
    question = request.form.get("question", "").strip()

    if not file:
        return jsonify({"error": "Please upload a PDF or TXT file."}), 400

    filename = file.filename.lower()

    try:
        if filename.endswith(".pdf"):
            reader = PdfReader(file)

            pages = [
                f"Page {i}: {page.extract_text() or ''}"
                for i, page in enumerate(reader.pages, start=1)
            ]

            document_text = "\n".join(pages)

        elif filename.endswith(".txt"):
            document_text = file.read().decode("utf-8")

        else:
            return jsonify({
                "error": "Only PDF and TXT files are supported."
            }), 400

        if not document_text.strip():
            return jsonify({"error": "No readable text found."}), 400

        if not question:
            question = "Summarize this document and list its key points."

        client = Groq(api_key=os.getenv("GROQ_API_KEY"))

        response = client.chat.completions.create(
            model="openai/gpt-oss-120b",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are ASAD AI. Answer using only "
                        "the uploaded document. Include page numbers "
                        "when available. If the answer is absent, say so."
                    )
                },
                {
                    "role": "user",
                    "content": (
                        f"Document:\n{document_text[:50000]}\n\n"
                        f"Question: {question}"
                    )
                }
            ]
        )

        return jsonify({
            "answer": response.choices[0].message.content
        })

    except Exception as e:
        print("DOCUMENT ERROR:", repr(e))
        return jsonify({"error": "Could not read document."}), 500


# IMAGE VISION

@app.route("/vision", methods=["POST"])
def vision():
    image = request.files.get("image")
    question = request.form.get("question", "Describe this image.")

    if not image:
        return jsonify({"answer": "Please upload an image."}), 400

    if image.mimetype not in [
        "image/jpeg", "image/png", "image/webp"
    ]:
        return jsonify({"answer": "Please use JPG, PNG or WEBP."}), 400

    try:
        image_data = base64.b64encode(image.read()).decode("utf-8")
        image_url = f"data:{image.mimetype};base64,{image_data}"

        client = Groq(api_key=os.getenv("GROQ_API_KEY"))

        response = client.chat.completions.create(
            model="qwen/qwen3.8-27b",
            max_tokens=512,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": question},
                    {
                        "type": "image_url",
                        "image_url": {"url": image_url}
                    }
                ]
            }]
        )

        return jsonify({
            "answer": response.choices[0].message.content
        })

    except Exception as e:
        print("VISION ERROR:", repr(e))
        return jsonify({"answer": "Image processing error."}), 502


# HOME

@app.route("/")
def home():
    return send_file("index.html")


@app.route("/preview")
def preview():
    return send_file("index-preview.html")


# IMAGE GENERATION

@app.route("/generate-image", methods=["POST"])
def generate_image():
    if "username" not in session:
        return jsonify({"error": "Please login first."}), 401

    try:
        data = request.get_json(silent=True) or {}
        prompt = data.get("prompt", "").strip()

        if not prompt or len(prompt) > 2048:
            return jsonify({
                "error": "Please enter a valid image description."
            }), 400

        account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID")
        api_token = os.getenv("CLOUDFLARE_API_TOKEN")

        if not account_id or not api_token:
            return jsonify({
                "error": "Image generation is not configured."
            }), 500

        url = (
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{account_id}/ai/run/@cf/black-forest-labs/flux-1-schnell"
        )

        response = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_token}"},
            json={"prompt": prompt, "steps": 4},
            timeout=120
        )

        result = response.json()

        if not response.ok or not result.get("result", {}).get("image"):
            print("IMAGE GENERATION ERROR:", result.get("errors"))
            return jsonify({"error": "Image generation failed."}), 502

        return jsonify({
            "image": "data:image/jpeg;base64,"
            + result["result"]["image"]
        })

    except Exception as e:
        print("IMAGE GENERATION ERROR:", repr(e))
        return jsonify({"error": "Image generation error."}), 502


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8001"))
    app.run(host="0.0.0.0", port=port)
