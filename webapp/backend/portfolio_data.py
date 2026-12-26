"""Public, strictly truthful portfolio content derived from resume/base_resume.docx.

Contains ZERO private tracker rows, job applications, CTC figures, phone number,
or personal email address. Only public career profile details and social links.
"""

from __future__ import annotations

import os
from typing import Any


def get_public_portfolio() -> dict[str, Any]:
    contact_email = (os.environ.get("PORTFOLIO_PUBLIC_EMAIL") or "").strip()
    return {
        "name": "Chaitanya Chalapaka",
        "initials": "CC",
        "role": "Software Engineer · Backend, Distributed Systems & AI Workflows",
        "location": "Hyderabad, India · Open to India & Remote",
        "availability": "Open to Mid-Level Backend / AI Product Engineering Roles",
        "tagline": (
            "Building resilient multi-tenant SaaS platforms in Java & Spring Boot, "
            "tuning production JVM/SQL systems at scale, and shipping practical LLM & MCP agent workflows."
        ),
        "summary": (
            "Software Engineer with 3+ years building and operating large-scale, multi-tenant "
            "enterprise systems in Java and Spring Boot. Proven record of root-cause debugging across "
            "distributed services, SQL performance tuning, and JVM/production reliability engineering on "
            "cloud-hosted deployments. Ships backend features, LLM-powered workflows, and internal MCP "
            "automation tooling that cut incident resolution time and improve system stability at scale."
        ),
        "links": {
            "linkedin": "https://linkedin.com/in/chaitanya-bhaskar",
            "github": "https://github.com/chaitanyabhaskar",
            "leetcode": "https://leetcode.com/u/chalapakachaitanya20/",
            "email": contact_email,
        },
        "metrics": [
            {"value": "3+", "label": "Years Production Engineering", "accent": "violet"},
            {"value": "150+", "label": "Production Issues Resolved", "accent": "cyan"},
            {"value": "90%", "label": "SLA Adherence Rate", "accent": "emerald"},
            {"value": "60%+", "label": "Response-Time Improvement", "accent": "amber"},
            {"value": "30%", "label": "SQL Query Speedup", "accent": "rose"},
            {"value": "9.0", "label": "B.Tech CS GPA (Dean's List)", "accent": "indigo"},
        ],
        "skill_groups": [
            {
                "category": "Languages",
                "icon": "code",
                "items": ["Java", "SQL", "Python", "JavaScript"],
            },
            {
                "category": "Backend & Frameworks",
                "icon": "server",
                "items": ["Spring Boot", "Hibernate / JPA", "REST APIs", "Microservices", "JDBC", "Kafka"],
            },
            {
                "category": "Databases",
                "icon": "database",
                "items": [
                    "Oracle",
                    "SQL Server",
                    "PostgreSQL",
                    "MySQL",
                    "MongoDB",
                    "Query Tuning & Indexing",
                    "T-SQL / PL-SQL",
                ],
            },
            {
                "category": "AI & LLM Engineering",
                "icon": "sparkles",
                "items": [
                    "OpenAI-Compatible APIs",
                    "Gemini / Groq (Llama 3.3)",
                    "Prompt Engineering",
                    "Structured Output Routing",
                    "Multi-Turn Context",
                    "AI Agent Workflows",
                    "MCP Tooling Automation",
                ],
            },
            {
                "category": "Cloud & DevOps",
                "icon": "cloud",
                "items": ["AWS (EC2, S3, RDS)", "Docker", "Jenkins", "Maven", "CI/CD"],
            },
            {
                "category": "Observability & Reliability",
                "icon": "activity",
                "items": [
                    "Sumo Logic",
                    "JVM / G1 GC Tuning",
                    "Thread & Heap Dump Forensics",
                    "Git / SVN",
                    "Jira",
                    "Postman / Swagger",
                ],
            },
        ],
        "experience": [
            {
                "company": "Infor",
                "role": "Software Engineer",
                "subtitle": "Promoted from Associate Software Engineer",
                "location": "Hyderabad, India",
                "period": "Aug 2023 – Present",
                "product": "Infor WMS — Multi-Tenant SaaS (Spring Boot)",
                "highlights": [
                    "Designed and delivered backend features for Infor WMS, a multi-tenant SaaS warehouse platform built on Spring Boot for cloud-hosted deployments across global customer farms.",
                    "Resolved 150+ production issues with 90% SLA adherence using Sumo Logic log analytics and systematic root-cause analysis across distributed workflows.",
                    "Led P1/P2 root-cause analysis, including JVM G1 heap-exhaustion and Full-GC death-spiral diagnosis via GC and thread-dump forensics, minimizing downtime.",
                    "Optimized SQL across Oracle and SQL Server by eliminating N+1 patterns (30% faster queries) and introducing caching strategies (60%+ faster response times).",
                    "Built internal MCP-based automation tooling for cloud monitoring, log triage, and diff/document generation to standardize incident workflows.",
                    "Developed and maintained multi-tenant RESTful APIs and owned SVN release branch merges across concurrent feature streams.",
                ],
                "tags": ["Java", "Spring Boot", "Oracle", "SQL Server", "Sumo Logic", "JVM/GC", "MCP"],
            }
        ],
        "projects": [
            {
                "id": "lifeos",
                "title": "LifeOS — AI Life-Tracking Platform",
                "category": "AI & LLM",
                "year": "2025",
                "tagline": "Converts a single natural-language sentence into structured logs across expense, nutrition, task, and workout modules.",
                "highlights": [
                    "Provider-agnostic LLM smart-input pipeline (Llama 3.3 70B via Groq) with confidence-threshold routing and clarification loops to prevent mislogging.",
                    "Per-user, per-day in-memory chat context window with bounded history and cold-start reconstruction from PostgreSQL.",
                    "Modular REST backend using repository pattern, DTO validation, JWT auth, SMTP OTP reset, versioned migrations, OpenAPI, and Postman docs.",
                    "Hardened with unit and property-based test suites across services, repositories, and utilities.",
                ],
                "tech": ["Node.js", "Express", "PostgreSQL", "React Native (Expo)", "Llama 3.3 / Groq", "JWT", "Docker", "Jest"],
                "repo": "https://github.com/chaitanyabhaskar",
                "accent": "violet",
            },
            {
                "id": "gold-finance",
                "title": "Gold Finance Backend System",
                "category": "Fintech",
                "year": "2024",
                "tagline": "Event-driven fintech microservices backend for Auth, User, and Transaction domains with dual-database persistence.",
                "highlights": [
                    "Scalable Spring Boot microservices architecture with event-driven messaging over Apache Kafka for real-time updates.",
                    "Implemented JWT authentication with role-based access control (RBAC) and OTP verification.",
                    "Designed a dual-database architecture (PostgreSQL + MongoDB) with distributed ID generation across services.",
                    "Containerized with Docker Compose and tuned performance using HikariCP connection pooling and query optimization.",
                ],
                "tech": ["Java", "Spring Boot", "Kafka", "PostgreSQL", "MongoDB", "Docker Compose", "HikariCP"],
                "repo": "https://github.com/chaitanyabhaskar",
                "accent": "amber",
            },
            {
                "id": "jobtool-platform",
                "title": "AI Job Intelligence & Command Center",
                "category": "Automation & AI",
                "year": "2026",
                "tagline": "Full-stack automation platform aggregating 100+ public ATS boards, vetting fit via Gemini, tailoring resumes, and tracking outreach.",
                "highlights": [
                    "Polls 100+ live Greenhouse, Lever, Ashby, and SmartRecruiters boards plus remote feeds with company/level anti-spam guards and Gemini fit scoring.",
                    "Includes read-only IMAP reply tracking, draft-first follow-up generation, dedicated Q&A automation, and tailored .docx resume generation.",
                    "Pairs a FastAPI backend (signed HttpOnly cookie auth + remote snapshot sync) with this responsive React analytics dashboard and public portfolio.",
                ],
                "tech": ["Python", "FastAPI", "React", "Gemini API", "Playwright", "Recharts", "Render"],
                "repo": "https://github.com/chaitanyabhaskar",
                "accent": "cyan",
            },
        ],
        "education": {
            "degree": "B.Tech in Computer Science & Engineering",
            "institution": "Maharaj Vijayaram Gajapathi Raj (MVGR) College of Engineering",
            "location": "Vizianagaram, India",
            "period": "2019 – 2023",
            "score": "GPA: 9.0 / 10",
            "honor": "Dean’s List (All Semesters)",
        },
        "certifications": [
            {"title": "AWS Cloud Technical Essentials", "issuer": "edX", "accent": "amber"},
            {"title": "AI For Everyone", "issuer": "Coursera", "accent": "violet"},
            {"title": "RPA Virtual Internship (Blue Prism)", "issuer": "AICTE", "accent": "cyan"},
        ],
    }
