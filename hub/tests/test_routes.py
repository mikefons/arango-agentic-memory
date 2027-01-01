"""Routes that code answers, for each framework."""

from __future__ import annotations

from pathlib import Path

from arango_memory_hub.facts import RepositoryFacts, Serve
from arango_memory_hub.read.repository import read_repository

from .repo_builder import make_repo

PY = '[project]\nname = "svc"\nversion = "1"\n'


def scan(tmp_path: Path, files: dict[str, str]) -> RepositoryFacts:
    return read_repository(make_repo(tmp_path / "repo", files))


def serves(facts: RepositoryFacts) -> list[Serve]:
    return [s for f in facts.files for s in f.serves]


def routes(facts: RepositoryFacts) -> set[tuple[str | None, str]]:
    return {(s.method, s.path) for s in serves(facts)}


def test_fastapi_prefixes_join_across_files(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "pyproject.toml": PY,
        "app/__init__.py": "",
        "app/config.py": (
            "from pydantic_settings import BaseSettings\n"
            "class Settings(BaseSettings):\n    API: str = '/api/v1'\n"
            "settings = Settings()\n"
        ),
        "app/models.py": "class User:\n    name: str\n\nclass UserOut:\n    id: int\n",
        "app/routes/__init__.py": "",
        "app/routes/users.py": (
            "from typing import Annotated\n"
            "from fastapi import APIRouter, Depends\n"
            "from app.models import User, UserOut\n"
            "router = APIRouter(prefix='/users', tags=['users'])\n"
            "class Db: ...\n"
            "@router.get('/')\n"
            "def many() -> list[UserOut]: ...\n"
            "@router.post('/{user_id:int}/items', response_model=UserOut)\n"
            "async def add(user_id: int, body: User, db: Db = Depends(Db)):\n    return None\n"
            "@router.api_route('/any', methods=['GET', 'PUT'])\n"
            "def both(): ...\n"
        ),
        "app/main.py": (
            "from fastapi import APIRouter, FastAPI\n"
            "from app.config import settings\n"
            "from app.routes import users\n"
            "from .routes.users import router as again\n"
            "app = FastAPI()\n"
            "api = APIRouter()\n"
            "api.include_router(users.router)\n"
            "app.include_router(api, prefix=settings.API)\n"
            "app.include_router(again, prefix='/old')\n"
            "@app.get('/files/{path:path}')\n"
            "def files(path: str): ...\n"
            "def health(): ...\n"
            "app.add_api_route('/health', health, methods=['GET'])\n"
        ),
    })  # fmt: skip
    both = {
        (method, f"{prefix}/users{path}")
        for prefix in ("/api/v1", "/old")
        for method, path in [("GET", ""), ("POST", "/{}/items"), ("GET", "/any"), ("PUT", "/any")]
    }
    assert routes(facts) == both | {("GET", "/files/{*}"), ("GET", "/health")}

    add = next(s for s in serves(facts) if s.path == "/api/v1/users/{}/items")
    assert add.handler is not None
    assert (add.registration.start, add.handler.start, add.handler.end) == (8, 9, 10)
    # The database comes from the framework, so it is not part of the contract.
    assert [(m.path, m.start) for m in add.models] == [("app/models.py", 1), ("app/models.py", 4)]


def test_an_application_made_or_filled_by_a_function(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "main.py": (
            "from fastapi import FastAPI\n"
            "from views import register\n"
            "def create_app() -> FastAPI:\n"
            "    app = FastAPI()\n"
            "    @app.get('/inner')\n"
            "    def inner(): ...\n"
            "    register(app)\n"
            "    return app\n"
            "app = create_app()\n"
            "@app.get('/outer')\n"
            "def outer(): ...\n"
        ),
        "views.py": (
            "def register(app):\n"
            "    @app.post('/registered')\n"
            "    def registered(): ...\n"
        ),
    })  # fmt: skip
    assert routes(facts) == {("GET", "/inner"), ("GET", "/outer"), ("POST", "/registered")}
    assert [(c.path, c.kind) for c in facts.components] == [(".", "service")]


def test_a_router_class_of_ones_own(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "routing.py": (
            "from fastapi import APIRouter as _APIRouter\n"
            "def get_router_class(route):\n"
            "    class _Router(_APIRouter):\n"
            "        pass\n"
            "    return _Router\n"
            "class Plain(_APIRouter): ...\n"
            "APIRouter = get_router_class(None)\n"
        ),
        "users.py": (
            "from routing import APIRouter\n"
            "router = APIRouter(prefix='/users')\n"
            "@router.get('/{id}')\n"
            "def one(id): ...\n"
        ),
        "main.py": (
            "from fastapi import FastAPI\n"
            "from routing import Plain\n"
            "from users import router as users\n"
            "v1 = Plain(prefix='/v1')\n"
            "v1.include_router(users)\n"
            "def fill(app, router=v1):\n"
            "    app.include_router(router)\n"
            "app = FastAPI()\n"
            "fill(app)\n"
        ),
    })  # fmt: skip
    assert routes(facts) == {("GET", "/v1/users/{}")}


def test_flask(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "pyproject.toml": PY,
        "app.py": (
            "from flask import Flask, Blueprint\n"
            "from flask.views import MethodView\n"
            "app = Flask(__name__)\n"
            "bp = Blueprint('b', __name__, url_prefix='/b')\n"
            "moved = Blueprint('m', __name__, url_prefix='/lost')\n"
            "@bp.route('/<int:id>', methods=['GET', 'DELETE'])\n"
            "def one(id): ...\n"
            "@moved.post('/x')\n"
            "def x(): ...\n"
            "@app.route('/plain')\n"
            "def plain(): ...\n"
            "class Things(MethodView):\n"
            "    def get(self): ...\n"
            "    def post(self): ...\n"
            "app.add_url_rule('/things', view_func=Things.as_view('things'))\n"
            "app.register_blueprint(bp)\n"
            "app.register_blueprint(moved, url_prefix='/m')\n"
        ),
    })  # fmt: skip
    assert routes(facts) == {
        ("GET", "/b/{}"), ("DELETE", "/b/{}"), ("POST", "/m/x"), ("GET", "/plain"),
        ("GET", "/things"), ("POST", "/things"),
    }  # fmt: skip


def test_django(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "manage.py": "",
        "site1/urls.py": (
            "from django.urls import include, path, re_path\n"
            "from rest_framework.routers import DefaultRouter\n"
            "from shop import views\n"
            "router = DefaultRouter()\n"
            "router.register('orders', views.OrderViewSet)\n"
            "urlpatterns = [\n"
            "    path('shop/', include('shop.urls')),\n"
            "    path('api/', include(router.urls)),\n"
            "    re_path(r'^old/(?P<pk>\\d+)/$', views.old),\n"
            "]\n"
            "urlpatterns += [path('extra/', views.old)]\n"
        ),
        "shop/__init__.py": "",
        "shop/urls.py": (
            "from django.urls import path\n"
            "from . import views\n"
            "urlpatterns = [path('items/<int:pk>/', views.Item.as_view()),\n"
            "               path('pay/', views.pay)]\n"
        ),
        "shop/views.py": (
            "from django.views import View\n"
            "from django.views.decorators.http import require_POST\n"
            "from rest_framework.decorators import action\n"
            "from rest_framework.viewsets import ModelViewSet\n"
            "class Item(View):\n    def get(self, request, pk): ...\n"
            "@require_POST\ndef pay(request): ...\n"
            "def old(request): ...\n"
            "class OrderViewSet(ModelViewSet):\n"
            "    @action(detail=True, methods=['post'])\n"
            "    def cancel(self, request, pk=None): ...\n"
        ),
    })  # fmt: skip
    assert routes(facts) == {
        ("GET", "/shop/items/{}"), ("POST", "/shop/pay"), (None, "/old/{}"), (None, "/extra"),
        ("GET", "/api/orders"), ("POST", "/api/orders"), ("GET", "/api/orders/{}"),
        ("PUT", "/api/orders/{}"), ("PATCH", "/api/orders/{}"), ("DELETE", "/api/orders/{}"),
        ("POST", "/api/orders/{}/cancel"),
    }  # fmt: skip


def test_django_lists_made_of_lists(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "manage.py": "",
        "site1/urls.py": (
            "from django.urls import include, path, re_path\n"
            "urlpatterns = [path('api/', include('app.urls')), re_path('^', include('old.urls'))]\n"
        ),
        "app/__init__.py": "",
        "app/urls/__init__.py": (
            "from .teams import urlpatterns as teams\n"
            "from .users import urlpatterns as users\n"
            "urlpatterns = [*teams, *users]\n"
        ),
        "app/urls/teams.py": (
            "from django.urls import path\nfrom app import views\n"
            "urlpatterns = [path('teams/', views.Teams.as_view())]\n"
        ),
        "app/urls/users.py": (
            "from django.urls import path\nfrom app import views\n"
            "urlpatterns = [\n"
            "    path('users/', views.Users.as_view({'get': 'list', 'post': 'create'})),\n"
            "    path('me/', views.Users.as_view(http_method_names=['get'])),\n"
            "]\n"
        ),
        "app/views.py": (
            "from rest_framework import generics\n"
            "class Base(generics.ListAPIView): ...\n"
            "class Teams(Base):\n    def delete(self, request): ...\n"
            "class Users: ...\n"
        ),
        "old/__init__.py": "",
        "old/urls.py": (
            "from django.urls import include, path\nfrom app import views\n"
            "_api = [path('tasks/', views.Teams.as_view())]\n"
            "urlpatterns = [path('old/', include((_api, 'old'), namespace='api'))]\n"
        ),
    })  # fmt: skip
    assert routes(facts) == {
        ("GET", "/api/teams"), ("DELETE", "/api/teams"), ("GET", "/api/users"),
        ("POST", "/api/users"), ("GET", "/api/me"), ("GET", "/old/tasks"), ("DELETE", "/old/tasks"),
    }  # fmt: skip


def test_express(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "package.json": '{"name": "api", "dependencies": {"express": "4"}}',
        "src/index.ts": (
            "import express from 'express';\n"
            "import users from './routes/users.js';\n"
            "import { items } from './routes';\n"
            "const app = express();\n"
            "app.use(express.json());\n"
            "app.set('port', 1);\n"
            "app.get('port');\n"
            "app.use('/api/users', auth, users);\n"
            "app.use('/api', items);\n"
            "app.get('/ping', (req, res) => res.send('ok'));\n"
            "app.get(/^\\/rx/, (req, res) => {});\n"
        ),
        "src/routes/index.ts": "export { router as items } from './items';\n",
        "src/routes/items.ts": (
            "import { Router } from 'express';\n"
            "export const router = Router();\n"
            "router.route('/items/:id').get(one).delete(async (req, res) => {});\n"
        ),
        "src/routes/users.ts": (
            "const express = require('express');\n"
            "const router = express.Router();\n"
            "router.post('/', create);\n"
            "router.get('/:id(\\\\d+)/posts', create);\n"
            "function create(req, res) {}\n"
            "export default router;\n"
        ),
    })  # fmt: skip
    assert routes(facts) == {
        ("POST", "/api/users"), ("GET", "/api/users/{}/posts"), ("GET", "/api/items/{}"),
        ("DELETE", "/api/items/{}"), ("GET", "/ping"),
    }  # fmt: skip


def test_nestjs(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "package.json": '{"name": "nest"}',
        "src/main.ts": "const app = await NestFactory.create(M);\napp.setGlobalPrefix('api');\n",
        "src/cats.controller.ts": (
            "export class CreateCat { name: string; }\n"
            "@Controller('cats')\n"
            "export class CatsController {\n"
            "  @Get() all() {}\n"
            "  @UseGuards(G)\n  @Post(':id/toys')\n"
            "  async add(@Param('id') id: string, @Body() body: CreateCat): Promise<void> {}\n"
            "}\n"
        ),
    })  # fmt: skip
    assert routes(facts) == {("GET", "/api/cats"), ("POST", "/api/cats/{}/toys")}
    add = next(s for s in serves(facts) if s.method == "POST")
    assert add.handler is not None and add.handler.start == 7
    assert [m.start for m in add.models] == [1]


def test_nextjs(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "web/package.json": '{"name": "web", "dependencies": {"next": "15"}}',
        "web/next.config.mjs": "export default { basePath: '/shop' };\n",
        "web/src/app/(site)/api/users/[id]/route.ts": (
            "export async function GET() {}\nexport const PATCH = handler(async () => {});\n"
        ),
        "web/app/api/[...rest]/route.ts": "async function h() {}\nexport { h as POST };\n",
        "web/pages/api/hello/index.ts": "export default function handler(req, res) {}\n",
        "web/pages/about.tsx": "export default function About() {}\n",
        "other/app/api/x/route.ts": "export async function GET() {}\n",
    })  # fmt: skip
    assert routes(facts) == {
        ("GET", "/shop/api/users/{}"), ("PATCH", "/shop/api/users/{}"),
        ("POST", "/shop/api/{*}"), (None, "/shop/api/hello"),
    }  # fmt: skip


def test_openapi_files_describe_routes_but_do_not_make_a_service(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "package.json": '{"name": "@acme/sdk"}',
        "openapi.yaml": (
            "openapi: 3.0.0\nservers:\n  - url: https://api.acme.com/v2\n"
            "paths:\n  /pets/{petId}:\n    parameters: []\n    get: {}\n"
        ),
        "swagger.json": '{"swagger": "2.0", "basePath": "/v1", "paths": {"/a": {"post": {}}}}',
        "broken.yaml": "openapi: 3\npaths: [1, 2]\n",
    })  # fmt: skip
    assert routes(facts) == {("GET", "/v2/pets/{}"), ("POST", "/v1/a")}
    assert {s.source for s in serves(facts)} == {"openapi"}
    assert [s.registration.start for s in serves(facts) if s.path.startswith("/v2")] == [5]
    assert [c.kind for c in facts.components] == ["library"]


def test_routes_in_tests_do_not_count(tmp_path: Path) -> None:
    app = "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/x')\ndef x(): ...\n"
    facts = scan(tmp_path, {
        "pyproject.toml": PY, "tests/app.py": app, "test_app.py": app, "src/app_test.py": app,
    })  # fmt: skip
    assert routes(facts) == set()


GO = "module example.com/shop\n\ngo 1.23\n"


def test_go_standard_library(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "go.mod": GO,
        "api/paths.go": 'package api\n\nconst Base = "/v1"\n',
        "api/server.go": (
            "package api\n"
            'import (\n\t"fmt"\n\t"net/http"\n)\n'
            "func Handler(s *Service) http.Handler {\n"
            "\tmux := http.NewServeMux()\n"
            '\tmux.HandleFunc("GET "+Base+"/jobs/{id}", auth(job(s)))\n'
            '\tmux.Handle("/files/", auth(http.HandlerFunc(s.files)))\n'
            '\tmux.HandleFunc(fmt.Sprintf("POST %s/jobs", Base), func(w http.ResponseWriter, '
            "r *http.Request) {})\n"
            "\treturn logged(mux)\n}\n"
            "func auth(next http.Handler) http.Handler { return next }\n"
            "func logged(next http.Handler) http.Handler { return next }\n"
            "func job(s *Service) http.HandlerFunc { return nil }\n"
            "type Service struct{}\n"
            "func (s *Service) files(w http.ResponseWriter, r *http.Request) {}\n"
        ),
        "main.go": (
            "package main\n"
            'import (\n\t"net/http"\n\t"example.com/shop/api"\n)\n'
            "func main() {\n"
            "\troot := http.NewServeMux()\n"
            '\troot.Handle("/shop/", http.StripPrefix("/shop", api.Handler(nil)))\n'
            '\thttp.HandleFunc("/healthz", nil)\n}\n'
        ),
        "api/server_test.go": (
            'package api\nimport "net/http"\n'
            'func TestX() { http.HandleFunc("/only-in-test", nil) }\n'
        ),
    })  # fmt: skip
    assert routes(facts) == {
        ("GET", "/shop/v1/jobs/{}"), (None, "/shop/files/{*}"), ("POST", "/shop/v1/jobs"),
        (None, "/healthz"),
    }  # fmt: skip
    job = next(s for s in serves(facts) if s.path.endswith("{}"))
    assert job.handler and (job.handler.path, job.handler.start) == ("api/server.go", 15)


def test_go_groups_closures_and_fields(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "go.mod": GO,
        "gin/server.go": (
            "package gin\n"
            'import "github.com/gin-gonic/gin"\n'
            "type Server struct { router *gin.Engine }\n"
            "type routes interface { Register(r gin.IRouter) }\n"
            "func New(all []routes) *Server {\n"
            "\ts := &Server{}\n\ts.router = gin.New()\n"
            '\tapi := s.router.Group("/api")\n'
            "\tfor _, one := range all { one.Register(api) }\n"
            "\ts.extra()\n\treturn s\n}\n"
            'func (s *Server) extra() { s.router.GET("/ping", nil) }\n'
            "type Users struct{}\n"
            "func (u *Users) Register(r gin.IRouter) {\n"
            '\tr.POST("/users/:id", u.save)\n\tr.Handle("DELETE", "/users/:id", u.save)\n}\n'
            "func (u *Users) save(c *gin.Context) {}\n"
        ),
        "chi/server.go": (
            "package chi\n"
            'import "github.com/go-chi/chi/v5"\n'
            "func New() *chi.Mux {\n"
            "\tr := chi.NewRouter()\n"
            '\tr.Route("/teams", func(r chi.Router) {\n'
            '\t\tr.With(auth).Get("/{id:[0-9]{4}}", show)\n'
            '\t\tr.Group(func(r chi.Router) { r.Put("/", show) })\n'
            '\t})\n\tr.Mount("/admin", admin())\n\treturn r\n}\n'
            "func admin() chi.Router {\n"
            '\tr := chi.NewRouter()\n\tr.Patch("/keys", show)\n\treturn r\n}\n'
        ),
        "mux/server.go": (
            "package mux\n"
            'import (\n\t"net/http"\n\t"github.com/gorilla/mux"\n)\n'
            "func New() *mux.Router {\n"
            "\tr := mux.NewRouter()\n"
            '\tv := r.PathPrefix("/m1").Subrouter()\n'
            '\tv.HandleFunc("/a/{id}", show).Methods("GET", http.MethodPut)\n'
            '\tv.Methods("POST").Path("/b").HandlerFunc(show)\n'
            '\tr.PathPrefix("/static").Handler(files)\n\treturn r\n}\n'
        ),
        "echo/server.go": (
            "package echo\n"
            'import (\n\t"github.com/labstack/echo/v4"\n\t"github.com/gofiber/fiber/v2"\n)\n'
            "func New() {\n"
            '\te := echo.New()\n\tg := e.Group("/e1", auth)\n'
            '\tg.GET("/x/:id", show, auth)\n\tg.Add("PUT", "/x", show)\n'
            '\tapp := fiber.New()\n\tapp.Group("/f1").Post("/y", show)\n}\n'
            "func show(c echo.Context) error { return nil }\n"
        ),
    })  # fmt: skip
    assert routes(facts) == {
        ("GET", "/ping"), ("POST", "/api/users/{}"), ("DELETE", "/api/users/{}"),
        ("GET", "/teams/{}"), ("PUT", "/teams"), ("PATCH", "/admin/keys"),
        ("GET", "/m1/a/{}"), ("PUT", "/m1/a/{}"), ("POST", "/m1/b"), (None, "/static/{*}"),
        ("GET", "/e1/x/{}"), ("PUT", "/e1/x"), ("POST", "/f1/y"),
    }  # fmt: skip


def test_flask_restx_classes(tmp_path: Path) -> None:
    facts = scan(tmp_path, {
        "pyproject.toml": PY,
        "libs/api.py": "from flask_restx import Api\n\nclass OurApi(Api):\n    pass\n",
        "web/__init__.py": (
            "from flask import Blueprint\nfrom flask_restx import Namespace\n"
            "from libs.api import OurApi\n"
            'bp = Blueprint("web", __name__, url_prefix="/web")\n'
            'api = OurApi(bp, version="1")\n'
            'root = Namespace("root", path="/")\n'
            'users = Namespace("users")\n'
            "from . import tags\n"
            "api.add_namespace(root)\napi.add_namespace(users)\n"
            'api.add_namespace(Namespace("unused"), path="/moved")\n'
        ),
        "web/tags.py": (
            "from flask_restx import Resource\nfrom . import api, root, users\n"
            "class Base(Resource):\n    def get(self): ...\n"
            '@root.route("/tags", "/labels")\n'
            "class Tags(Base):\n    def post(self): ...\n"
            '@users.route("/<uuid:id>", endpoint="user")\n'
            "class User(Resource):\n    def delete(self, id): ...\n"
            "class Ping(Resource):\n    def get(self): ...\n"
            'api.add_resource(Ping, "/ping")\n'
        ),
        "app.py": "from flask import Flask\nfrom web import bp\n"
                  "app = Flask(__name__)\napp.register_blueprint(bp)\n",
    })  # fmt: skip
    assert routes(facts) == {
        ("GET", "/web/tags"), ("POST", "/web/tags"), ("GET", "/web/labels"),
        ("POST", "/web/labels"), ("DELETE", "/web/users/{}"), ("GET", "/web/ping"),
    }  # fmt: skip
