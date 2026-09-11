from __future__ import annotations

import dataclasses
import enum
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from sqlglot import parse_one, exp
import pprint


@dataclass
class TableSchema:
    
    table_name: str
    column_names: list[str]
    column_dtypes: list[str]
    column_dtype_params: list[dict[str, Any]]
    column_constraints: list[str]

@dataclass(init=False)
class RegistryProvider:
    
    sources_file: str
    targets_file: str
    seperator: str
    
    sources: dict[str, TableSchema]
    targets: dict[str, TableSchema]
    
    
    def __init__(self, sources_file: str, targets_file: str, seperator: str = "--####"):
        self.sources_file = sources_file
        self.targets_file = targets_file
        self.seperator = seperator
        self._param_dtypes = set(["VARCHAR", "nvarchar", "CHAR", "NCHAR", "VARBINARY", "BINARY", "DECIMAL", "DATETIME", "DATETIME2" ,"TIME", "DATETIMEOFFSET", "FLOAT", "NUMERIC"])
        self.sources = {}
        self.targets = {}
        
        self._read_sources()
        self._read_targets()
        
    def _parse_table(self, table_schema: str):
        ast = parse_one(table_schema)
        
        if isinstance(ast, exp.Create):
            table_name = ast.this.this.this.this
            column_names = []
            column_dtypes = []
            column_dtype_params = []
            column_constraints = []
            for col_exp in ast.this.expressions:
                column_names.append(col_exp.this.this)
                dtype = col_exp.kind.this.value
                dtype_param = [str(e.this) for e in col_exp.kind.expressions] 
                if dtype in self._param_dtypes and dtype_param:
                    
                dtype = f"{dtype}({",".join(dtype_param)})" if dtype_param else f"{dtype}"
                column_dtypes.append(dtype)
                column_constraints.append(" ".join([str(e.kind) for e in col_exp.constraints])) 
                
            return table_name, TableSchema(
                table_name=table_name,
                column_names=column_names,
                column_dtypes=column_dtypes,
                column_dtype_params=column_dtype_params
                column_constraints=column_constraints
            )
        else:
            raise ValueError("Statement is not a \"Create Table\" statement")
        
        
    def _read_sources(self):
        with open(self.sources_file, "r", encoding="utf-8") as f:
            schemas = f.read()
        
        sources_schemas = schemas.split(self.seperator)
        
        for source in sources_schemas:
            table_name, table = self._parse_table(source)
            if table_name not in self.sources:
                self.sources[table_name] = table
            

            
    def _read_targets(self):
        with open(self.targets_file, "r", encoding="utf-8") as f:
            schemas = f.read()
        
        targets_schemas = schemas.split(self.seperator)
        
        for target in targets_schemas:
            table_name, table = self._parse_table(target)
            if table_name not in self.targets:
                self.targets[table_name] = table


        
        
        
       
    

    
    


