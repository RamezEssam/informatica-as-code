from __future__ import annotations

import dataclasses
import enum
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from sqlglot import parse_one, exp
import pprint



@dataclass
class TableField:
    field_name: str
    field_dtype: str
    field_dtype_params: dict[str, str]
    field_constraints: dict[str, bool]

@dataclass
class TableSchema:
    
    table_name: str
    fields: list[TableField]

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
        self._param_dtypes = set(["VARCHAR", "NVARCHAR", "CHAR", "NCHAR", "VARBINARY", "BINARY", "DECIMAL", "DATETIME", "DATETIME2" ,"TIME", "DATETIMEOFFSET", "FLOAT", "NUMERIC"])
        self.sources = {}
        self.targets = {}
        
        self._read_sources()
        self._read_targets()
        
    def _parse_dtype_pram(self, dtype: str, dtype_param: list[str]):
        
        if not dtype_param:
            return {}
            
        dtype = dtype.upper()
        
        

        if dtype in ("VARCHAR", "NVARCHAR", "CHAR", "NCHAR", "VARBINARY", "BINARY"):
            return {"n": dtype_param[0]}

        elif dtype in ("DECIMAL", "NUMERIC"):
            return {
                "p": dtype_param[0],
                "s": dtype_param[1],
            }

        elif dtype in ("DATETIME2", "TIME", "DATETIMEOFFSET"):
            return {"scale": dtype_param[0]}

        elif dtype == "FLOAT":
            return {"n": dtype_param[0]}

        elif dtype in ("DATETIME",):
            return {}

        else:
            return {}
            
    def _parse_constraints(self, constraints):
        return {
            constraint.kind.__class__.__name__: True
            for constraint in constraints
        }
            
    def _parse_table(self, table_schema: str):
        ast = parse_one(table_schema)
        
        if isinstance(ast, exp.Create):
            table_name = ast.this.this.this.this
            table_fields = []
            
            for col_exp in ast.this.expressions:
                column_name = col_exp.this.this
                dtype = col_exp.kind.this.value
                dtype_params = [str(e.this) for e in col_exp.kind.expressions]
                column_dtype_params = self._parse_dtype_pram(dtype, dtype_params)             
                column_constraints = self._parse_constraints(col_exp.constraints)
                table_fields.append(
                    TableField(
                        field_name=column_name,
                        field_dtype=dtype,
                        field_dtype_params=column_dtype_params,
                        field_constraints=column_constraints
                    )
                )
                
            return table_name.upper(), TableSchema(
                table_name=table_name.upper(),
                fields=table_fields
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


        
        
        
       
    

    
    


