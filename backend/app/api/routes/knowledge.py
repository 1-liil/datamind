from fastapi import APIRouter
from pydantic import BaseModel, Field

# 创建知识库路由
router = APIRouter(prefix="/knowledge", tags=["knowledge"])


# 定义知识的数据格式
class KnowledgeCreate(BaseModel):
    title: str = Field(min_length=1)
    content: str = Field(min_length=1)


# 暂时把知识保存在内存中
knowledge_list: list[KnowledgeCreate] = []


# 添加知识接口
@router.post("/documents")
def add_knowledge(document: KnowledgeCreate):
    knowledge_list.append(document)

    return {
        "message": "知识添加成功",
        "document": document
    }


# 查询知识接口
@router.get("/documents")
def get_knowledge():
    return {
        "count": len(knowledge_list),
        "data": knowledge_list
    }